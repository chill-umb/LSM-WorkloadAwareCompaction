#!/usr/bin/env bash
# Tier 3, the preflight (plan §6.4; CLAUDE.md "Tests"). Runs the checks in
# order and writes the marker PREFLIGHT_PASSED, bound to the db_bench, plugin
# and code hashes, which run_experiment.sh requires before any long run.
#
#   CONFIRM_PREFLIGHT_VERIFICATION=YES 01_preflight.sh           this machine
#   CONFIRM_PREFLIGHT_VERIFICATION=YES 01_preflight.sh workers   from the prime:
#       every machine of worker_private_ip.txt at once (below, lib/workers.sh)
#
#   1 rebuild the Release db_bench (and the plugin)   4 the evaluator smoke (no
#   2 tier 1 and tier 2 suites                          parity runs since 2026-12-05)
#   3 ACT-1 on the real binary                        5 controller smoke (turn_vdn)
#                                                       and the plugin's fallbacks,
#                                                       then the online-prices smoke
#                                                     6 the workload suite (D-29)
#
# A step whose component does not exist yet is skipped and recorded as skipped;
# a run whose arms need that step is then refused by 03. A step whose component
# exists but whose check is not wired in here fails, so nothing passes by
# omission. Wire each step in the same change that builds its component.
set -Eeuo pipefail

PIPELINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB="$PIPELINE_DIR/lib"
PROJECT_ROOT="$(cd "$PIPELINE_DIR/../.." && pwd)"
cd "$PROJECT_ROOT"
# shellcheck source=config.sh
source "$LIB/config.sh"

# 01_preflight.sh workers, from the prime: this preflight on every machine of
# worker_private_ip.txt at once, each in tmux session fleet-preflight there
# (lib/workers.sh). One line per machine as it ends, naming the steps it
# skipped (a skipped step 5 leaves 02 without c_set); last line
# PREFLIGHT_EXIT=0 when every machine passed.
if [[ "${1:-}" == workers ]]; then
  [[ "${CONFIRM_PREFLIGHT_VERIFICATION:-}" == YES ]] || {
    echo "This runs the preflight on every machine of the worker list." \
         "Set CONFIRM_PREFLIGHT_VERIFICATION=YES to start." >&2
    exit 2
  }
  WORKERS_STEP=01
  # shellcheck source=lib/workers.sh
  source "$LIB/workers.sh"
  preflight_worker() {  # $1 = index, $2 = IP, $3 = log
    local ip="$2" log="$3" host why="" started="$SECONDS" rc=0 skipped
    WORKERS_WHY=""
    : > "$log"
    if ! host="$(workers_reach "$ip" "$log")"; then
      why="$host"
      host=""
    else
      workers_job "$ip" fleet-preflight "$log" "ulimit -n \"\$(ulimit -Hn)\" 2>/dev/null
cd $(printf %q "$WORKERS_REMOTE_ROOT") || exit 1
CONFIRM_PREFLIGHT_VERIFICATION=YES bash scripts/dbbench_pipeline/01_preflight.sh" || rc=$?
      if [[ -n "$WORKERS_WHY" ]]; then
        why="$WORKERS_WHY"
      elif (( rc != 0 )); then
        why="$(grep -a 'FAIL' "$log" | tail -n 1 || true)"
        [[ -n "$why" ]] || why="$(grep -av '^JOB_EXIT=' "$log" | tail -n 1 || true)"
        why="exit $rc: $why"
      fi
    fi
    skipped="$(grep -a '^skipped: ' "$log" | tail -n 1 || true)"
    workers_report "$ip" "$host" "$why" "preflight passed${skipped:+ ($skipped)}" "$log" "$started"
  }
  workers_load
  workers_run_all preflight_worker preflight passed PREFLIGHT_EXIT 1
fi
(( $# == 0 )) || { echo "usage: $0 [workers]" >&2; exit 2; }

if [[ "${CONFIRM_PREFLIGHT_VERIFICATION:-}" != "YES" ]]; then
  echo "This rebuilds db_bench, builds the Debug test tree and runs the" >&2
  echo "preflight; the marker goes to $PREFLIGHT_MARKER." >&2
  echo "Set CONFIRM_PREFLIGHT_VERIFICATION=YES to start." >&2
  exit 2
fi

if [[ "$PYTHON_VENV" = /* ]]; then
  PYTHON="$PYTHON_VENV/bin/python"
else
  PYTHON="$PROJECT_ROOT/$PYTHON_VENV/bin/python"
fi
[[ -x "$PYTHON" ]] || { echo "Missing $PYTHON; run step 00 first." >&2; exit 1; }
DB_BENCH="$DBBENCH_BUILD_DIR/db_bench"

# A retry must not reuse or clear the previous attempt's retained data.
if [[ "$KEEP_DATABASES" == 1 ]]; then
  mkdir -p "$PREFLIGHT_WORK_DIR" "$DB_ROOT"
  PREFLIGHT_WORK_DIR="$(mktemp -d "$PREFLIGHT_WORK_DIR/attempt-XXXXXXXX")"
  DB_ROOT="$(mktemp -d "$DB_ROOT/attempt-XXXXXXXX")"
  echo "[preflight] keeping results in $PREFLIGHT_WORK_DIR and databases in $DB_ROOT"
fi

passed=()
skipped=()
pass() { echo "[step $1] PASS"; passed+=("$1"); }
skip() { echo "[step $1] SKIP: $2"; skipped+=("$1=$2"); }
unwired() {
  echo "[step $1] FAIL: $2 exists, but this step is not wired into 13 yet" \
       "(plan §6.4)." >&2
  exit 1
}

# A stale marker must not outlive a failed preflight.
rm -f "$PREFLIGHT_MARKER"

echo "=== step 1: rebuild the Release db_bench and the plugin ==="
"$LIB/build_rocksdb.sh"
"$LIB/build_db_bench.sh"
# The identity 03 and the marker bind: the executable plus its librocksdb.
DB_BENCH_IDENTITY="$("$PYTHON" "$LIB/preflight_marker.py" identity \
  --db-bench "$DB_BENCH" --explain)"
echo "db_bench identity (executable + librocksdb): $DB_BENCH_IDENTITY"
if [[ -d controller ]]; then
  # The plugin needs only the fork's headers, so it has its own small tree.
  # Step 7 binds its hash into the marker, and 03 checks it.
  cmake -S controller -B "$CONTROLLER_BUILD_DIR" -DCMAKE_BUILD_TYPE=Release
  cmake --build "$CONTROLLER_BUILD_DIR" --target rl_controller \
    --parallel "$BUILD_JOBS"
  echo "plugin sha256: $(sha256sum "$CONTROLLER_PLUGIN" | awk '{print $1}')"
fi
pass 1

echo "=== step 2: tier 1 and tier 2 suites ==="
"$LIB/run_python_tests.sh"
"$LIB/build_test_trees.sh"
pass 2

echo "=== step 3: ACT-1 on the real binary ==="
"$PYTHON" "$LIB/check_actuation.py" --db-bench "$DB_BENCH" \
  --work-dir "$PREFLIGHT_WORK_DIR/act1" \
  --output "$PREFLIGHT_WORK_DIR/act1_report.json"
pass 3

echo "=== step 4: the evaluator smoke at 1M, T=2 ==="
# Stock RocksDB is built here for step 6's generator check. The parity runs
# that stood here (ACT-4: the patched binary at m = 1 against stock RocksDB;
# ARCH-5: the plugin in hold-only mode against the native arm) were removed on
# 2026-12-05 (owner): at PARITY_PAIRS pairs they ended undecided most of the
# time, and batches then ran with no preflight at all. They still run by hand:
# PARITY_CHECK=act4|arch5 lib/check_native_parity.sh.
"$LIB/build_stock_db_bench.sh"
# The evaluator (Gate N0 item 5): one 03 native arm at 1M, T=2, run exactly
# as a Gate N2 arm (settle, host log, stamps) and scored by 04, whose
# self-checks must pass. 04 exits non-zero if it refuses the arm.
EVALUATOR_RESULTS="$PREFLIGHT_WORK_DIR/evaluator"
rm -rf "$EVALUATOR_RESULTS" "$DB_ROOT/preflight-evaluator"
CONFIRM_EXPERIMENTS=YES EXPERIMENT_ARMS=native WORKLOAD_SIZES_M=1 \
  SIZE_RATIOS=2 REPEATS=1 RESUME=0 RESULTS_ROOT="$EVALUATOR_RESULTS" \
  DB_ROOT="$DB_ROOT/preflight-evaluator" "$LIB/run_experiment.sh"
"$PYTHON" "$LIB/summarize_runs.py" \
  --results "$EVALUATOR_RESULTS" --summary-only
"$PYTHON" - "$EVALUATOR_RESULTS/graphs/summary.csv" <<'PY'
import csv, sys
rows = list(csv.DictReader(open(sys.argv[1])))
if len(rows) != 1 or rows[0]["settle_ok"] != "1":
    raise SystemExit("[step 4] FAIL: the native arm was not scored as a "
                     "Programme 1 arm (no settled measured phase)")
print(f"[step 4] evaluator: {rows[0]['measured_operations']} operations, "
      f"throughput {float(rows[0]['throughput_ops_per_second']):.0f} ops/s, "
      f"stall fraction {float(rows[0]['stall_fraction']):.4f}")
PY
pass 4

echo "=== step 5: controller smoke, turn_vdn at 2M, T=2 ==="
# The turn_vdn arm (controller/turn.h) at 2M, T=2, with turns of 10k
# operations so the trainer learns and pushes within the run. 03 runs 28
# (mode turn) on it; 28 runs again requiring at least one judged change and
# ACT-3 (99% of changes in the published score within one control
# interval); 37 --strict requires at least 3 versions written and loaded,
# ARCH-1 (finite scores and losses) and ARCH-6 (every logged score equal to
# Python's forward pass of its archived version, every greedy choice the
# same), and measures c_set, the price of one SetOptions call, from the
# calls' wall time and an OPTIONS file's bytes (turn_smoke_turn_vdn_report.json;
# the turn settings take it by hand). 04 must score it. Then the fallback
# (A-Impl-8) twice, on 1M runs that 03 must refuse (exit 8) and that
# 28 --expect-fallback accepts: a start L0 trigger (16) outside the plugin's
# [k0_min, k0_cap] (the refusal batch v3b's K 16 starts met), and
# weights_required 1 with no weights yet (the trainer writes its first only
# after it has trained).
LEARNER_PRICES="${LEARNER_PRICES_FILE:-$DBBENCH_BUILD_DIR/prices.provisional.json}"
if [[ ! -d controller ]]; then
  skip 5 "no controller/ plugin (plan §3)"
elif [[ ! -f "$LEARNER_PRICES" ]]; then
  skip 5 "no schema-6 prices at $LEARNER_PRICES (stage 30)"
else
  TURN_RESULTS="$PREFLIGHT_WORK_DIR/turn_smoke"
  rm -rf "$TURN_RESULTS" "$DB_ROOT/preflight-turn-smoke"
  mkdir -p "$TURN_RESULTS"
  turn_settings="$TURN_RESULTS/turn_settings.json"
  "$PYTHON" - "$TURN_SETTINGS_FILE" "$turn_settings" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))
s["plugin"].update(turn_ops=10000, turn_explore_turns=50)
s["trainer"].update(min_replay=16, batch=8)
json.dump(s, open(sys.argv[2], "w"), indent=2)
PY
  CONFIRM_EXPERIMENTS=YES EXPERIMENT_ARMS=turn_vdn WORKLOAD_SIZES_M=2 \
    SIZE_RATIOS=2 REPEATS=1 RESUME=0 PLUGIN_PLACEHOLDERS=1 DIAGNOSTIC_RUN=1 \
    CONTROLLER_OBJECTIVE_MODE=balanced PRICES_FILE="$LEARNER_PRICES" \
    TURN_SETTINGS_FILE="$turn_settings" KEEP_DATABASES=1 \
    RESULTS_ROOT="$TURN_RESULTS/results" \
    DB_ROOT="$DB_ROOT/preflight-turn-smoke" \
    "$LIB/run_experiment.sh"
  turn_arm="$TURN_RESULTS/results/2M/T2/turn_vdn"
  "$PYTHON" "$LIB/check_plugin_run.py" \
    --stdout "$turn_arm/run.log" --decisions "$turn_arm/decisions.jsonl" \
    --transitions "$turn_arm/transitions.jsonl" --mode turn --min-changes 1 \
    --output "$PREFLIGHT_WORK_DIR/turn_smoke_changes_report.json"
  options_bytes="$(find "$DB_ROOT/preflight-turn-smoke/2M/T2/turn_vdn" -maxdepth 1 \
    -name 'OPTIONS-*' -printf '%T@ %s\n' 2>/dev/null | sort -n | tail -n 1 |
    awk '{print $2}')"
  "$PYTHON" "$LIB/check_turn_run.py" \
    --result "$turn_arm" --prices "$LEARNER_PRICES" \
    ${options_bytes:+--options-bytes "$options_bytes"} --min-pushes 3 --strict \
    --output "$PREFLIGHT_WORK_DIR/turn_smoke_turn_vdn_report.json"
  if [[ "$KEEP_DATABASES" != 1 ]]; then rm -rf "$DB_ROOT/preflight-turn-smoke"; fi
  "$PYTHON" "$LIB/summarize_runs.py" \
    --results "$TURN_RESULTS/results" --summary-only
  "$PYTHON" - "$TURN_RESULTS/results/graphs/summary.csv" <<'PY'
import csv, sys
rows = {r["arm"]: r for r in csv.DictReader(open(sys.argv[1]))}
if rows.get("turn_vdn", {}).get("settle_ok") != "1":
    raise SystemExit("[step 5] FAIL: the turn_vdn arm was not scored as a "
                     "Programme 1 arm (no settled measured phase)")
print(f"[step 5] turn_vdn: {rows['turn_vdn']['measured_operations']} operations, "
      f"throughput {float(rows['turn_vdn']['throughput_ops_per_second']):.0f} ops/s")
PY
  for case in k16 weights; do
    FALLBACK="$PREFLIGHT_WORK_DIR/fallback_$case"
    rm -rf "$FALLBACK" "$DB_ROOT/preflight-fallback-$case"
    mkdir -p "$FALLBACK"
    case_env=(TURN_SETTINGS_FILE="$turn_settings")
    if [[ "$case" == k16 ]]; then
      case_env+=(L0_COMPACTION_TRIGGER=16)
    else
      "$PYTHON" - "$turn_settings" "$FALLBACK/turn_settings.json" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))
s["plugin"]["weights_required"] = 1
json.dump(s, open(sys.argv[2], "w"), indent=2)
PY
      case_env=(TURN_SETTINGS_FILE="$FALLBACK/turn_settings.json")
    fi
    fallback=0
    env "${case_env[@]}" CONFIRM_EXPERIMENTS=YES EXPERIMENT_ARMS=turn_vdn \
      WORKLOAD_SIZES_M=1 SIZE_RATIOS=2 REPEATS=1 RESUME=0 PLUGIN_PLACEHOLDERS=1 \
      DIAGNOSTIC_RUN=1 CONTROLLER_OBJECTIVE_MODE=balanced \
      PRICES_FILE="$LEARNER_PRICES" RESULTS_ROOT="$FALLBACK/results" \
      DB_ROOT="$DB_ROOT/preflight-fallback-$case" \
      "$LIB/run_experiment.sh" || fallback=$?
    (( fallback == 8 )) || {
      echo "[step 5] FAIL: the $case fallback arm ended with exit $fallback," \
           "not 03's plugin-check refusal (8)" >&2
      exit 1
    }
    fallback_arm="$FALLBACK/results/1M/T2/turn_vdn"
    "$PYTHON" "$LIB/check_plugin_run.py" \
      --stdout "$fallback_arm/run.log" \
      --decisions "$fallback_arm/decisions.jsonl" \
      --transitions "$fallback_arm/transitions.jsonl" --mode turn \
      --expect-fallback --output "$PREFLIGHT_WORK_DIR/fallback_${case}_report.json"
    if [[ "$KEEP_DATABASES" != 1 ]]; then rm -rf "$DB_ROOT/preflight-fallback-$case"; fi
  done
  # Online prices (zero calibration; opt-in): an L0-only
  # turn_vdn arm at 2M, T=2, that prices every turn from its own host log
  # (ONLINE_PRICES=1, cost stride 64). 03 must accept it (no fallback); the
  # host log must be schema >= 5 with cost records and no problems; the
  # trainer must log online_prices lines with finite, positive prices and
  # end with online_prices 1.
  ONLINE="$PREFLIGHT_WORK_DIR/online_smoke"
  rm -rf "$ONLINE" "$DB_ROOT/preflight-online-smoke"
  mkdir -p "$ONLINE"
  "$PYTHON" - "$turn_settings" "$ONLINE/turn_settings.json" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))
s["plugin"].update(turn_acting=1, turn_periods="1", turn_slow_explore_decisions=1,
                   turn_l0_target_rungs=1, turn_l0_switch_margin=0.2)
s["trainer"].update(online_prices=1, l0_warmup_turns=8, l0_refresh_turns=8)
json.dump(s, open(sys.argv[2], "w"), indent=2)
PY
  CONFIRM_EXPERIMENTS=YES EXPERIMENT_ARMS=turn_vdn WORKLOAD_SIZES_M=2 \
    SIZE_RATIOS=2 REPEATS=1 RESUME=0 PLUGIN_PLACEHOLDERS=1 DIAGNOSTIC_RUN=1 \
    CONTROLLER_OBJECTIVE_MODE=read PRICES_FILE="$LEARNER_PRICES" \
    ONLINE_PRICES=1 RL_COST_SAMPLE_STRIDE=64 DECAY=0 LEVEL_READS=1 \
    TURN_SETTINGS_FILE="$ONLINE/turn_settings.json" \
    RESULTS_ROOT="$ONLINE/results" \
    DB_ROOT="$DB_ROOT/preflight-online-smoke" \
    "$LIB/run_experiment.sh"
  if [[ "$KEEP_DATABASES" != 1 ]]; then rm -rf "$DB_ROOT/preflight-online-smoke"; fi
  "$PYTHON" "$LIB/check_online_smoke.py" "$ONLINE/results/2M/T2/turn_vdn" \
    --output "$PREFLIGHT_WORK_DIR/online_smoke_report.json"
  pass 5
fi

echo "=== step 6: the workload suite (PREREGISTRATION D-29) ==="
# (a) 32: the suite options of the db_bench step 1 built, end to end on small
# trees, against stock RocksDB (step 4's 01c) where they are off: unchanged
# draws when off, the key-sign fix, decoupling, W1-W5, refusals.
# (b) the runs' path: a small tree from 31 at the suite's geometry and memory
# cap, and every workload, W1-W5, run on checked copies of it by 03 (a native
# arm each, and on W1 the plugin's hold arm too), scored by 04: settled,
# W4's inserts counted, W5's three phases in phases.csv adding up to the run.
SUITE_WORK="$PREFLIGHT_WORK_DIR/suite"
rm -rf "$SUITE_WORK" "$DB_ROOT/preflight-suite"
"$LIB/check_suite_generator.sh" "$DB_BENCH" \
  "$STOCK_BUILD_DIR/db_bench" "$SUITE_WORK/generator"
suite_env=(WRITE_BUFFER_SIZE="$SUITE_WRITE_BUFFER_SIZE"
           TARGET_FILE_SIZE="$SUITE_TARGET_FILE_SIZE"
           BLOCK_CACHE_SIZE="$SUITE_BLOCK_CACHE_SIZE"
           OPEN_FILES="$SUITE_OPEN_FILES" RUN_MEMORY_MAX="$SUITE_MEMORY_MAX"
           SIZE_RATIOS=4 MAX_BYTES_FOR_LEVEL_BASE=67108864
           L0_COMPACTION_TRIGGER=4)
tree_line="$(env "${suite_env[@]}" CONFIRM_PRELOAD=YES PRELOAD_KEYS=500000 \
  TREE_ROOT="$SUITE_WORK/trees" "$LIB/preload_tree.sh" | tail -n 1)"
[[ "$tree_line" == TREE_DIR=* ]] || {
  echo "[step 6] FAIL: 31 built no tree" >&2
  exit 1
}
for workload in W1 W2 W3 W4 W5; do
  arms=native
  [[ "$workload" != W1 || ! -d controller ]] || arms="native hold"
  env "${suite_env[@]}" CONFIRM_EXPERIMENTS=YES SUITE_WORKLOAD="$workload" \
    TREE_DIR="${tree_line#TREE_DIR=}" EXPERIMENT_ARMS="$arms" \
    PLUGIN_PLACEHOLDERS=1 WORKLOAD_SIZES_M=1 REPEATS=1 RESUME=0 \
    RESULTS_ROOT="$SUITE_WORK/$workload" \
    DB_ROOT="$DB_ROOT/preflight-suite/$workload" \
    "$LIB/run_experiment.sh"
  "$PYTHON" "$LIB/summarize_runs.py" \
    --results "$SUITE_WORK/$workload" --summary-only
done
"$PYTHON" - "$SUITE_WORK" "$([[ -d controller ]] && echo 1 || echo 0)" <<'PY'
import csv, sys
from pathlib import Path
work, plugin = Path(sys.argv[1]), sys.argv[2] == "1"
def rows(workload, name):
    with (work / workload / "graphs" / name).open() as handle:
        return list(csv.DictReader(handle))
for workload in ("W1", "W2", "W3", "W4", "W5"):
    summary = rows(workload, "summary.csv")
    arms = sorted(r["arm"] for r in summary)
    wanted = ["hold", "native"] if workload == "W1" and plugin else ["native"]
    if arms != wanted or any(r["settle_ok"] != "1" or
                             r["suite_workload"] != workload for r in summary):
        raise SystemExit(f"[step 6] FAIL: {workload}: arms {arms}, not a "
                         "settled suite run of each of {wanted}")
    native = next(r for r in summary if r["arm"] == "native")
    inserts = float(native["insert_operations"])
    if (workload == "W4") != (inserts > 0):
        raise SystemExit(f"[step 6] FAIL: {workload} served {inserts} inserts")
    note = ""
    if workload == "W5":
        phases = [p for p in rows(workload, "phases.csv") if p["arm"] == "native"]
        served = [float(p["phase_operations"]) for p in phases]
        if [p["phase"] for p in phases] != ["1", "2", "3"] or \
                sum(served) != float(native["measured_operations"]):
            raise SystemExit(f"[step 6] FAIL: W5's phases {served} do not "
                             "split its run")
        note = f", phases {served}"
    print(f"[step 6] {workload}: {native['measured_operations']} operations, "
          f"throughput {float(native['throughput_ops_per_second']):.0f} ops/s, "
          f"inserts {inserts:.0f}{note}")
PY
if [[ "$KEEP_DATABASES" != 1 ]]; then rm -rf "$DB_ROOT/preflight-suite" "$SUITE_WORK/trees"; fi
pass 6

if (( ISOLATE_TREE_COPY )) && [[ "$KEEP_DATABASES" == 1 ]]; then
  sweep_dirs=()
  [[ -d "$DB_ROOT" ]] && sweep_dirs+=("$DB_ROOT")
  [[ -d "$PREFLIGHT_WORK_DIR" ]] && sweep_dirs+=("$PREFLIGHT_WORK_DIR")
  if (( ${#sweep_dirs[@]} )); then
    "$PYTHON" "$LIB/prewarm_db.py" --sweep "${sweep_dirs[@]}" ||
      echo "[preflight] warning: could not sweep preflight cache" >&2
  fi
fi

echo "=== step 7: write the marker ==="
# The plugin built in step 1 is bound into the marker (plan §6.4's last step);
# without controller/ the marker records it as absent, as before.
plugin_args=()
if [[ -d controller ]]; then plugin_args=(--plugin "$CONTROLLER_PLUGIN"); fi
"$PYTHON" "$LIB/preflight_marker.py" write \
  --marker "$PREFLIGHT_MARKER" --db-bench "$DB_BENCH" "${plugin_args[@]}" \
  --passed "${passed[@]}" --skipped "${skipped[@]}"
echo "passed: ${passed[*]}"
echo "skipped: ${skipped[*]:-none}"
echo "03 accepts a long run only when every step its arms need passed:"
echo "native and static arms need 1-4, the plugin's arms (hold, turn_vdn) also 5;"
echo "a suite workload (SUITE_WORKLOAD) or a tree's preload (31) also needs 6."
