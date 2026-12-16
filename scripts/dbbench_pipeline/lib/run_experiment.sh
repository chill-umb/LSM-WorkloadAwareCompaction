#!/usr/bin/env bash
# Run db_bench arms: native, fixed multiplier profiles (static:<name>), and the
# controller plugin's hold and turn_vdn arms. db_bench generates every workload.
set -Eeuo pipefail

PIPELINE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIB="$PIPELINE_DIR/lib"
PROJECT_ROOT="$(cd "$PIPELINE_DIR/../.." && pwd)"
cd "$PROJECT_ROOT"
# shellcheck source=config.sh
source "$LIB/config.sh"

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  cat <<'USAGE'
Usage:
  CONFIRM_EXPERIMENTS=YES scripts/dbbench_pipeline/lib/run_experiment.sh

Configuration is read from scripts/dbbench_pipeline/lib/config.sh and can be
overridden with environment variables.

Arms (each settles after the load and is scored from the first mixgraph
operation to the end of the drain; PATHWAYS H §5):
  native             RocksDB's leveled compaction as shipped, every
                     multiplier 1
  static:<name>      the same with the fixed multiplier vector in
                     STATIC_PROFILE_<name> (":"-separated, one entry per
                     level); one T and one size per matrix
  hold               the controller plugin (CONTROLLER_PLUGIN) in hold-only
                     mode from m = 1: it never acts (ARCH-5's parity arm),
                     or makes the scheduled change HOLD_APPLY_* gives
                     (diagnostic runs)
  turn_vdn           the turn learner (controller/turn.h), one agent per
                     level; settings in TURN_SETTINGS_FILE;
                     rl_agent/learner/turn_trainer.py learns while the arm
                     runs. Cold every run. DECAY, PRIOR, L0_BILL and
                     COMPACT_FLOOR are its feature flags (config.sh).
  LEVEL_READS=1      hold and turn_vdn arms (logging only, any run): every
                     turn line carries every level's read counts over the
                     turn; the hold arm logs them per LEVEL_READS_OPS
                     operations. 28 checks them against the host log; not
                     in the fingerprint.
Each controller arm's config is composed by plugin_config.py, priced for
CONTROLLER_OBJECTIVE_MODE, and refused while a value it needs is
undecided; every controller run is checked by check_plugin_run.py.
USAGE
  exit 0
fi
[[ $# -eq 0 ]] || { echo "Unexpected argument: $1" >&2; exit 2; }
if [[ "${CONFIRM_EXPERIMENTS:-}" != "YES" ]]; then
  echo "This starts the configured experiment matrix." >&2
  echo "Review config.sh, then set CONFIRM_EXPERIMENTS=YES." >&2
  exit 2
fi
# PREREGISTRATION D-29 §2: a suite workload sets its own profile, family,
# keys, mix and decoupling (config.sh), before anything below reads them.
apply_suite_workload || exit 1

if [[ "$DBBENCH_BUILD_DIR" = /* ]]; then
  DB_BENCH="$DBBENCH_BUILD_DIR/db_bench"
else
  DB_BENCH="$PROJECT_ROOT/$DBBENCH_BUILD_DIR/db_bench"
fi
if [[ "$PYTHON_VENV" = /* ]]; then
  PYTHON="$PYTHON_VENV/bin/python"
else
  PYTHON="$PROJECT_ROOT/$PYTHON_VENV/bin/python"
fi
[[ -x "$DB_BENCH" ]] || {
  echo "Missing $DB_BENCH; run steps 01 and 02 first." >&2
  exit 1
}
# The interim instruments (PREREGISTRATION D-23 §3(a), D-24 §2): a binary
# without --rl_host_log_stride writes no counter snapshots, so a positive
# stride needs one that has it. instrument_subset, D-24 §2's run manifest,
# records which instruments the binary carries.
[[ "$RL_HOST_LOG_STRIDE" =~ ^[0-9]+$ ]] || {
  echo "RL_HOST_LOG_STRIDE must be a whole number of operations." >&2
  exit 1
}
# --help exits non-zero (gflags), so its text is read first, not piped.
db_bench_help="$("$DB_BENCH" --help 2>&1 || true)"
if grep -q 'rl_host_log_stride' <<<"$db_bench_help"; then
  INSTRUMENT_SUBSET=interim-1
else
  INSTRUMENT_SUBSET=d21
  if (( RL_HOST_LOG_STRIDE > 0 )); then
    echo "$DB_BENCH has no --rl_host_log_stride (a binary before the interim" \
         "instruments); set RL_HOST_LOG_STRIDE=0 to run it." >&2
    exit 1
  fi
fi
host_log_stride=()
(( RL_HOST_LOG_STRIDE == 0 )) ||
  host_log_stride=(--rl_host_log_stride="$RL_HOST_LOG_STRIDE")
# Sampled scans (config.sh RL_SCAN_SAMPLE_STRIDE; host log schema 4): a positive stride needs a binary that has
# --rl_scan_sample_stride. Only controller arms get it (run_arm); natives never sample.
[[ "$RL_SCAN_SAMPLE_STRIDE" =~ ^[0-9]+$ ]] || {
  echo "RL_SCAN_SAMPLE_STRIDE must be a whole number of seeks (0 = none)." >&2
  exit 1
}
if (( RL_SCAN_SAMPLE_STRIDE > 0 )) && ! grep -q 'rl_scan_sample_stride' <<<"$db_bench_help"; then
  echo "$DB_BENCH has no --rl_scan_sample_stride (a binary before host log" \
       "schema 4); set RL_SCAN_SAMPLE_STRIDE=0 to run it." >&2
  exit 1
fi
# Sampled foreground timings (config.sh RL_COST_SAMPLE_STRIDE; host log schema 5): the same rules.
[[ "$RL_COST_SAMPLE_STRIDE" =~ ^[0-9]+$ ]] || {
  echo "RL_COST_SAMPLE_STRIDE must be a whole number of operations (0 = none)." >&2
  exit 1
}
# Online prices (config.sh ONLINE_PRICES): the turn arms' trainer prices
# every turn from the host log's cost records, so they must be sampled, and
# the turn settings must say so too (online_prices 1), and only then.
[[ "$ONLINE_PRICES" =~ ^[01]$ ]] || {
  echo "ONLINE_PRICES must be 0 or 1." >&2
  exit 1
}
if (( ONLINE_PRICES )) && (( RL_COST_SAMPLE_STRIDE == 0 )); then
  echo "ONLINE_PRICES=1 needs RL_COST_SAMPLE_STRIDE > 0 (the host log's cost records)." >&2
  exit 1
fi
if (( RL_COST_SAMPLE_STRIDE > 0 )) && ! grep -q 'rl_cost_sample_stride' <<<"$db_bench_help"; then
  echo "$DB_BENCH has no --rl_cost_sample_stride (a binary before host log" \
       "schema 5); set RL_COST_SAMPLE_STRIDE=0 to run it." >&2
  exit 1
fi
[[ -x "$PYTHON" ]] || PYTHON="$(command -v python3)"
# The binary's identity (metadata dbbench_sha256, fingerprint binary<sha>):
# db_bench as loaded, i.e. the executable plus the librocksdb it loads, where
# all the fork's code is. A file hash of db_bench alone misses a fork change.
DBBENCH_SHA256="$("$PYTHON" "$LIB/preflight_marker.py" identity --db-bench "$DB_BENCH")"
# Written by build_rocksdb.sh. A build directory predating it records the
# architecture as unrecorded rather than blocking the run.
BUILD_PROVENANCE="$(dirname "$DB_BENCH")/build_provenance.env"
ROCKSDB_PORTABLE_BUILT="unrecorded"
BUILD_CXX_VERSION="unrecorded"
if [[ -f "$BUILD_PROVENANCE" ]]; then
  ROCKSDB_PORTABLE_BUILT="$(awk -F= '/^rocksdb_portable=/ {print $2}' "$BUILD_PROVENANCE")"
  BUILD_CXX_VERSION="$(awk -F= '/^build_cxx=/ {sub(/^build_cxx=/, ""); print}' "$BUILD_PROVENANCE")"
fi
RESEARCH_OBJECTIVE_SHA256="$(sha256sum config/research_objective_contract.json | awk '{print $1}')"

# options.ttl (config.sh DBBENCH_TTL_SECONDS; 0 = off, the default since 2026-11-22; empty = RocksDB's default).
if [[ -n "$DBBENCH_TTL_SECONDS" && ! "$DBBENCH_TTL_SECONDS" =~ ^[0-9]+$ ]]; then
  echo "DBBENCH_TTL_SECONDS is seconds (an integer, 0 = off) or empty, not '$DBBENCH_TTL_SECONDS'" >&2
  exit 1
fi
TTL_FINGERPRINT="${DBBENCH_TTL_SECONDS:+:ttl$DBBENCH_TTL_SECONDS}"

# Nothing reads STATIC_CAPACITY_SCALES (WP1) or LEVEL_TARGET_MULTIPLIERS (the
# retired regular arm's), so a leftover setting would be silently ignored.
# Refuse it instead.
if [[ -n "${STATIC_CAPACITY_SCALES:-}${RL_STATIC_CAPACITY_SCALES:-}${LEVEL_TARGET_MULTIPLIERS:-}" ]]; then
  echo "Fixed multipliers are an arm now: static:<name> with" \
       "STATIC_PROFILE_<name> (\":\"-separated, e.g. 1:1:1:1:1:2:1)." >&2
  exit 1
fi
# Level target multipliers go to db_bench as its option, which RocksDB
# validates at open. The fingerprint gains an ltm segment only when they are
# set, so an unscaled run keeps its identity and stays poolable. A static arm
# takes its profile's vector; m = 1 is no vector at all.
arm_multipliers() {  # $1=arm; prints the vector, nothing for m = 1
  local name variable
  case "$1" in
    native|turn_vdn) ;;
    hold) printf '%s' "$HOLD_START_M" ;;  # empty unless a diagnostic run sets it
    static:*)
      name="${1#static:}"
      variable="STATIC_PROFILE_$name"
      [[ -n "${!variable:-}" ]] || {
        echo "Arm $1 needs its vector in $variable." >&2
        return 1
      }
      printf '%s' "${!variable}"
      ;;
    *) echo "Unsupported experiment arm: $1" >&2; return 1 ;;
  esac
}
# The turn learner (controller/turn.h), one agent per level.
is_turn_arm() { [[ "$1" == turn_vdn ]]; }
is_controller_arm() { [[ "$1" == hold ]] || is_turn_arm "$1"; }
CONTROLLER_MATRIX=0
arm_vectors=()
declare -A seen_arm=()
for arm in $EXPERIMENT_ARMS; do
  [[ -z "${seen_arm[$arm]:-}" ]] || {
    echo "EXPERIMENT_ARMS names $arm twice." >&2
    exit 1
  }
  seen_arm["$arm"]=1
  [[ "$arm" =~ ^(native|hold|turn_vdn|static:[A-Za-z0-9_]+)$ ]] || {
    echo "Unsupported experiment arm: $arm (native, hold, turn_vdn or static:<name>)" >&2
    exit 1
  }
  if is_controller_arm "$arm"; then
    CONTROLLER_MATRIX=1
  fi
  vector="$(arm_multipliers "$arm")" || exit 1
  [[ -z "$vector" || "$vector" =~ ^[0-9.]+(:[0-9.]+)*$ ]] || {
    echo "Arm $arm: multipliers must be \":\"-separated numbers: $vector" >&2
    exit 1
  }
  if [[ "$arm" == hold && -n "$vector" ]]; then
    (( DIAGNOSTIC_RUN )) || {
      echo "HOLD_START_M (the hold arm's start multipliers) is for a" \
           "diagnostic run only (DIAGNOSTIC_RUN=1)." >&2
      exit 1
    }
  fi
  [[ -z "$vector" ]] || arm_vectors+=("$arm=$vector")
done
# A vector from STATIC_PROFILE_<name> was measured at one point (T, size),
# so it runs at that point only.
for arm in $EXPERIMENT_ARMS; do
  if [[ "$arm" == static:* ]] &&
     (( $(wc -w <<< "$SIZE_RATIOS") > 1 || $(wc -w <<< "$WORKLOAD_SIZES_M") > 1 )); then
    echo "Arm $arm is a measured profile, one per (T, size); run it with one" \
         "SIZE_RATIOS and one WORKLOAD_SIZES_M value." >&2
    exit 1
  fi
done
# RocksDB refuses a bad vector only when the DB opens, hours into a matrix.
# Check each profile now as ColumnFamilyData::ValidateOptions will
# (db/column_family.cc): one entry per level, entry 0 = 1, the rest in
# [0.5, 2.0], and no level's target below the one above it at any T.
if (( ${#arm_vectors[@]} )); then
  "$PYTHON" - "$NUM_LEVELS" "$SIZE_RATIOS" "${arm_vectors[@]}" <<'PY' || exit 1
import sys
levels, ratios = int(sys.argv[1]), [float(t) for t in sys.argv[2].split()]
for item in sys.argv[3:]:
    arm, vector = item.split("=", 1)
    m = [float(v) for v in vector.split(":")]
    problem = (f"{len(m)} entries for {levels} levels" if len(m) != levels
               else "entry 0 must be 1" if m[0] != 1.0
               else "entries 1.. must lie in [0.5, 2.0]"
               if any(not 0.5 <= v <= 2.0 for v in m[1:])
               else next((f"level {i + 1}'s target is below level {i}'s at T={t:g}"
                          for t in ratios for i in range(1, levels - 1)
                          if m[i + 1] * t < m[i]), None))
    if problem:
        raise SystemExit(f"Arm {arm}: {vector}: {problem}")
PY
fi

# Expand a taskset -c list ("0-7,12") into one CPU number per line.
expand_cpu_list() {
  local part start end
  [[ -n "$1" ]] || return 0
  for part in ${1//,/ }; do
    if [[ "$part" =~ ^([0-9]+)-([0-9]+)$ ]]; then
      start="${BASH_REMATCH[1]}"; end="${BASH_REMATCH[2]}"
      (( start <= end )) || { echo "Inverted CPU range: $part" >&2; return 1; }
      seq "$start" "$end"
    elif [[ "$part" =~ ^[0-9]+$ ]]; then
      echo "$part"
    else
      echo "Malformed CPU list element: $part" >&2
      return 1
    fi
  done
}

# CPUs sharing a last-level cache with this one. Empty when the kernel exports
# no L3 index, which is not an error.
l3_siblings() {
  local index level
  for index in /sys/devices/system/cpu/cpu"$1"/cache/index*; do
    [[ -r "$index/level" && -r "$index/shared_cpu_list" ]] || continue
    level="$(<"$index/level")"
    [[ "$level" == 3 ]] || continue
    expand_cpu_list "$(<"$index/shared_cpu_list")"
    return 0
  done
}

# How many distinct last-level caches the machine exposes. Zero when it
# exposes none, in which case no cache claim can be checked either way.
count_l3_domains() {
  local cpu
  for cpu in $(expand_cpu_list "$(</sys/devices/system/cpu/online)"); do
    l3_siblings "$cpu" | sort -n | tr '\n' ','
    echo
  done | sort -u | grep -c . || echo 0
}

# The online CPUs' governors for the metadata, "unavailable" without cpufreq.
# A CPU that SMT off took offline keeps cpufreq files that refuse reads (a node
# with SMT on in firmware, 2026-10-27). CPU_SYSFS lets the tests use a fake tree.
cpu_governors() {
  local sysfs="${CPU_SYSFS:-/sys/devices/system/cpu}" cpu governors
  governors="$(for cpu in $(expand_cpu_list "$(<"$sysfs/online")"); do
                 cat "$sysfs/cpu$cpu/cpufreq/scaling_governor" 2>/dev/null
               done | sort -u | paste -sd,)" || true
  echo "${governors:-unavailable}"
}

DBBENCH_LAUNCHER=()
CONTROLLER_LAUNCHER=()
SAMPLER_LAUNCHER=()
if [[ -n "$DBBENCH_CPUS" || -n "$CONTROLLER_CPUS" ]]; then
  command -v taskset >/dev/null || {
    echo "CPU pinning was requested but taskset is not installed." >&2
    echo "Install util-linux, or clear DBBENCH_CPUS and CONTROLLER_CPUS." >&2
    exit 1
  }
  [[ -n "$DBBENCH_CPUS" && -n "$CONTROLLER_CPUS" ]] || {
    echo "Pin both DBBENCH_CPUS and CONTROLLER_CPUS, or neither." >&2
    echo "Pinning one leaves the other free to run on its cores." >&2
    exit 1
  }
  dbbench_expanded="$(expand_cpu_list "$DBBENCH_CPUS")" || exit 1
  controller_expanded="$(expand_cpu_list "$CONTROLLER_CPUS")" || exit 1
  online_expanded="$(expand_cpu_list "$(</sys/devices/system/cpu/online)")" || exit 1
  mapfile -t dbbench_cpu_set <<< "$dbbench_expanded"
  mapfile -t controller_cpu_set <<< "$controller_expanded"
  online_cpus=" $(tr '\n' ' ' <<< "$online_expanded")"
  for cpu in "${dbbench_cpu_set[@]}" "${controller_cpu_set[@]}"; do
    [[ "$cpu" =~ ^[0-9]+$ ]] || {
      echo "Unusable CPU set: $DBBENCH_CPUS / $CONTROLLER_CPUS" >&2
      exit 1
    }
    [[ "$online_cpus" == *" $cpu "* ]] || {
      echo "CPU $cpu is not online; check lscpu -e before pinning." >&2
      exit 1
    }
  done
  # Overlapping sets time-share a core, which is the interference the pinning
  # exists to remove.
  for cpu in "${controller_cpu_set[@]}"; do
    for other in "${dbbench_cpu_set[@]}"; do
      (( cpu != other )) || {
        echo "DBBENCH_CPUS and CONTROLLER_CPUS both contain CPU $cpu." >&2
        exit 1
      }
    done
  done
  # Distinct cores are not enough when they share a last-level cache: the
  # controller then evicts db_bench cache lines from a core of its own. Only
  # refuse when the machine actually offers a disjoint choice.
  shared_l3=""
  for cpu in "${dbbench_cpu_set[@]}"; do
    dbbench_l3=" $(l3_siblings "$cpu" | tr '\n' ' ')"
    for other in "${controller_cpu_set[@]}"; do
      [[ "$dbbench_l3" != *" $other "* ]] || shared_l3="$cpu/$other"
    done
  done
  if [[ -n "$shared_l3" ]]; then
    l3_domains="$(count_l3_domains)"
    if (( l3_domains > 1 )); then
      echo "CPUs ${shared_l3%%/*} and ${shared_l3##*/} share a last-level cache," >&2
      echo "so the controller would evict db_bench cache lines from its own core." >&2
      echo "This machine exposes $l3_domains L3 domains; pick the two sets from" >&2
      echo "different ones. Inspect:" >&2
      echo "  cat /sys/devices/system/cpu/cpu0/cache/index3/shared_cpu_list" >&2
      exit 1
    fi
    echo "[pinning] this machine exposes one L3 domain, so db_bench and the" >&2
    echo "[pinning] controller share it. Cache interference is not eliminated." >&2
  fi
  DBBENCH_LAUNCHER=(taskset -c "$DBBENCH_CPUS")
  CONTROLLER_LAUNCHER=(taskset -c "$CONTROLLER_CPUS")
  echo "[pinning] db_bench CPUs $DBBENCH_CPUS, controller CPUs $CONTROLLER_CPUS"
  # The machine sampler (SYS_SAMPLER) runs on the CPUs neither set holds.
  sampler_cpus="$(for cpu in $online_expanded; do
                    [[ " ${dbbench_cpu_set[*]} ${controller_cpu_set[*]} " == *" $cpu "* ]] || echo "$cpu"
                  done | paste -sd,)"
  [[ -z "$sampler_cpus" ]] || SAMPLER_LAUNCHER=(taskset -c "$sampler_cpus")
fi

# Pathway B1. mixgraph builds hot key ranges only when at least one
# keyrange_dist_* is nonzero; all-zero is uniform random keys. keyrange_num
# alone does nothing without them, so the two travel together.
[[ "$WORKLOAD_SKEW" =~ ^[012]$ ]] || {
  echo "WORKLOAD_SKEW must be 0, 1 or 2; got: $WORKLOAD_SKEW" >&2
  exit 1
}
# The skew flags themselves come from dbbench_shared_flags (config.sh).
SKEW_FINGERPRINT=""
if [[ "$WORKLOAD_SKEW" == "1" ]]; then
  [[ "$KEYRANGE_NUM" =~ ^[1-9][0-9]*$ ]] || {
    echo "KEYRANGE_NUM must be a positive integer; got: $KEYRANGE_NUM" >&2
    exit 1
  }
  # Only the swept axis and the value floor go in the identity; every other
  # constant of the fit is fixed by WORKLOAD_PROFILE. Conditional, like the cap
  # segment, so a uniform control arm keeps the shorter identity.
  SKEW_FINGERPRINT=":skew${KEYRANGE_NUM}-${VALUE_THETA}"
fi
[[ "$SKEW_FINGERPRINT" =~ ^(:skew[0-9]+-[0-9.]+)?$ ]] || {
  echo "KEYRANGE_NUM and VALUE_THETA must be plain numbers." >&2
  exit 1
}
# D-13 §3: the power-law family's segment, emitted only for it so Assoc runs
# stay poolable. Its operation mix is the contract's.
POWER_FINGERPRINT=""
WORKLOAD_FAMILY=uniform
case "$WORKLOAD_SKEW" in
  1) WORKLOAD_FAMILY=assoc ;;
  2)
    WORKLOAD_FAMILY=powerlaw_get95
    # 07 and frontier_analysis group arms by profile.
    [[ "$WORKLOAD_PROFILE" != assoc-v1 ]] || {
      echo "WORKLOAD_SKEW=2 needs a WORKLOAD_PROFILE of its own, not assoc-v1." >&2
      exit 1
    }
    POWER_FINGERPRINT=":pow${KEY_DIST_A}-${KEY_DIST_B}"
    [[ "$POWER_FINGERPRINT" =~ ^:pow[0-9.]+-[0-9.]+$ ]] || {
      echo "KEY_DIST_A and KEY_DIST_B must be plain numbers." >&2
      exit 1
    }
    # A suite workload is checked against its own family's entry below.
    if [[ -z "$SUITE_WORKLOAD" ]]; then
    "$PYTHON" - "$MIX_GET_RATIO" "$MIX_PUT_RATIO" "$MIX_SEEK_RATIO" \
      config/research_objective_contract.json <<'PY' || exit 1
import json, sys
spec = json.load(open(sys.argv[4]))["workloads"]["powerlaw_get95"]
wanted = [spec["mix_get_ratio"], spec["mix_put_ratio"], spec["mix_seek_ratio"]]
if [float(v) for v in sys.argv[1:4]] != wanted:
    raise SystemExit(f"WORKLOAD_SKEW=2 is the contract's power-law workload: "
                     f"set MIX_GET/PUT/SEEK_RATIO to {wanted}")
PY
    fi
    ;;
esac
# A suite workload names its family (D-29 §2): W3-W5 are their own families
# although W3 shares W2's keys and W4 and W5 have uniform keys.
[[ -z "$SUITE_FAMILY" ]] || WORKLOAD_FAMILY="$SUITE_FAMILY"
# q-bar for the family and h_w, from the contract (PREREGISTRATION D-13 §1
# and §6); q-bar is null until the dated amendment records it. q-bar and the
# prices file enter the fingerprint only when set (OBJ-2, OBJ-5).
mapfile -t contract_values < <("$PYTHON" - "$WORKLOAD_FAMILY" \
  config/research_objective_contract.json <<'PY'
import json, sys
from decimal import Decimal
contract = json.load(open(sys.argv[2]))
value = contract["reference_rate"]["ops_per_second"].get(sys.argv[1])
# Every digit, never an exponent: the fingerprint's qbar is [0-9.]+.
print("none" if value is None else format(Decimal(repr(float(value))), "f"))
print(contract["measured_phase"]["hold_seconds"])
PY
)
REFERENCE_RATE="${contract_values[0]}"
[[ "$SETTLE_HOLD_SECONDS" == "${contract_values[1]}" ]] || {
  echo "SETTLE_HOLD_SECONDS=$SETTLE_HOLD_SECONDS; D-13 §6 preregisters" \
       "${contract_values[1]} s." >&2
  exit 1
}
QBAR_SEGMENT=""
[[ "$REFERENCE_RATE" == none ]] || QBAR_SEGMENT=":qbar${REFERENCE_RATE}"
PRICES_SHA256=""
PRICES_SEGMENT=""
if [[ -f "$PRICES_FILE" ]]; then
  PRICES_SHA256="$(sha256sum "$PRICES_FILE" | awk '{print $1}')"
  PRICES_SEGMENT=":prices${PRICES_SHA256}"
fi
# PREREGISTRATION D-22 (j): provisional prices price only a run marked
# diagnostic; the preflight's smoke runs are diagnostic by definition. The
# status goes into metadata.env; 04 and plugin_config decide by it.
[[ "$DIAGNOSTIC_RUN" =~ ^[01]$ ]] || {
  echo "DIAGNOSTIC_RUN must be 0 or 1." >&2
  exit 1
}
# Only where placeholders are allowed: controller arms of a short smoke run,
# or a hold-only matrix (below).
if (( CONTROLLER_MATRIX )) && [[ "$PLUGIN_PLACEHOLDERS" == 1 ]]; then
  DIAGNOSTIC_RUN=1
fi
PRICES_STATUS=""
if [[ -n "$PRICES_SHA256" ]]; then
  PRICES_STATUS="$(PYTHONPATH="$LIB" "$PYTHON" - "$PRICES_FILE" <<'PY'
import json, sys
import research_objective
try:
    contract, _ = research_objective.load_contract()
    record = json.load(open(sys.argv[1]))
    print("final" if research_objective.prices_final(record, contract)
          else "provisional")
except (ValueError, KeyError, AttributeError, OSError):
    print("unreadable")
PY
)"
  if [[ "$PRICES_STATUS" == provisional ]]; then
    if (( DIAGNOSTIC_RUN )); then
      echo "[prices] $PRICES_FILE holds provisional prices (D-22 j): this" \
           "diagnostic run's J is provisional"
    else
      echo "[prices] $PRICES_FILE holds provisional prices (D-22 j): arms are" \
           "scored without J, and controller arms are refused, unless" \
           "DIAGNOSTIC_RUN=1" >&2
    fi
  fi
fi

# Controller arms (plan §5): the plugin 13 built, and each arm's config
# composed now, so an undecided value stops the matrix before any run.
PLUGIN_PATH=""
PLUGIN_SHA256=""
if (( CONTROLLER_MATRIX )); then
  [[ "$CONTROLLER_PLUGIN" = /* ]] && PLUGIN_PATH="$CONTROLLER_PLUGIN" \
    || PLUGIN_PATH="$PROJECT_ROOT/$CONTROLLER_PLUGIN"
  [[ -f "$PLUGIN_PATH" ]] || {
    echo "Missing $PLUGIN_PATH; 13's step 1 builds the plugin." >&2
    exit 1
  }
  PLUGIN_SHA256="$(sha256sum "$PLUGIN_PATH" | awk '{print $1}')"
  [[ "$PLUGIN_PLACEHOLDERS" =~ ^[01]$ ]] || {
    echo "PLUGIN_PLACEHOLDERS must be 0 or 1." >&2
    exit 1
  }
  [[ "$DECAY" =~ ^[01]$ ]] || {
    echo "DECAY must be 0 or 1 (the turn arms' anchor decay)." >&2
    exit 1
  }
  [[ "$PRIOR" =~ ^[01]$ ]] || {
    echo "PRIOR must be 0 or 1 (the turn arms' L0 prior)." >&2
    exit 1
  }
  [[ "$L0_BILL" =~ ^[01]$ ]] || {
    echo "L0_BILL must be 0 or 1 (the turn arms' L0 bill)." >&2
    exit 1
  }
  [[ "$COMPACT_FLOOR" =~ ^[01]$ ]] || {
    echo "COMPACT_FLOOR must be 0 or 1 (the turn arms' compact floor)." >&2
    exit 1
  }
  [[ "$LEVEL_READS" =~ ^[01]$ ]] || {
    echo "LEVEL_READS must be 0 or 1 (the hold and turn arms' per-level read log)." >&2
    exit 1
  }
  [[ "$LEVEL_READS_OPS" =~ ^[1-9][0-9]*$ ]] && (( LEVEL_READS_OPS >= 1000 )) || {
    echo "LEVEL_READS_OPS must be a whole number >= 1000 (the hold arm's read window)." >&2
    exit 1
  }
  # A hold-only matrix may take them at any length (D-31's step runs): the
  # hold-only plugin never acts (controller/policy.cc), so the placeholders
  # reach only its logs; its one change is the scheduled one, checked
  # against the placeholder bounds [0.5, 2]. Placeholders make the run
  # diagnostic (above).
  if (( PLUGIN_PLACEHOLDERS )) && [[ "$(echo $EXPERIMENT_ARMS)" != hold ]]; then
    for size_m in $WORKLOAD_SIZES_M; do
      (( size_m <= PREFLIGHT_SHORT_RUN_MAX_M )) || {
        echo "PLUGIN_PLACEHOLDERS=1 is for the preflight's smoke runs only" \
             "(at most ${PREFLIGHT_SHORT_RUN_MAX_M}M operations)." >&2
        exit 1
      }
    done
  fi
fi
# Writes $1's config to $2 with its logs beside it; prints placeholder notes.
# The turn arm also takes its seed ($3) and its weights file beside the
# config.
compose_plugin_config() {  # $1=arm, $2=output, $3=learner seed
  local placeholder_flag=() learner_flag=() prices_flag=(--prices "$PRICES_FILE")
  # Online prices: the turn arms' config carries seed prices (plugin_config
  # --online-prices); the settings' online_prices must agree.
  if is_turn_arm "$1"; then
    local settings_online
    settings_online="$("$PYTHON" -c 'import json, sys
s = json.load(open(sys.argv[1])); t = s.get("trainer", s)
print(int(t.get("online_prices", 0)))' "$TURN_SETTINGS_FILE")" || return 1
    if [[ "$settings_online" != "$ONLINE_PRICES" ]]; then
      echo "ONLINE_PRICES=$ONLINE_PRICES but $TURN_SETTINGS_FILE has online_prices" \
           "$settings_online: they must agree." >&2
      return 1
    fi
    (( ! ONLINE_PRICES )) || prices_flag=(--online-prices)
  fi
  (( ! PLUGIN_PLACEHOLDERS )) || placeholder_flag=(--placeholders)
  (( ! DIAGNOSTIC_RUN )) || placeholder_flag+=(--diagnostic)
  # beta* other than the headline: plugin_config refuses it unless diagnostic.
  [[ -z "$CONTROLLER_BETA_STAR" ]] ||
    placeholder_flag+=(--beta-star "$CONTROLLER_BETA_STAR")
  # The contract's q-bar is open: a diagnostic run may name a stand-in.
  [[ -z "$CONTROLLER_QBAR_STANDIN" ]] ||
    placeholder_flag+=(--q-bar-standin "$CONTROLLER_QBAR_STANDIN")
  # The turn arm's settings, seed and weights, and its decay, L0 prior, L0
  # bill and compact floor feature flags (config.sh DECAY, PRIOR, L0_BILL,
  # COMPACT_FLOOR).
  if is_turn_arm "$1"; then
    learner_flag=(--learner-settings "$TURN_SETTINGS_FILE"
                  --seed "${3:-1}" --weights-path "$(dirname "$2")/weights.bin"
                  --decay "$DECAY" --prior "$PRIOR" --l0-bill "$L0_BILL"
                  --compact-floor "$COMPACT_FLOOR")
  fi
  # The per-level read log (config.sh LEVEL_READS; logging only): the hold
  # and turn arms, the hold arm with its window.
  if [[ "$1" == hold ]] || is_turn_arm "$1"; then
    learner_flag+=(--level-reads "$LEVEL_READS")
    [[ "$1" != hold || "$LEVEL_READS" != 1 ]] ||
      learner_flag+=(--level-reads-ops "$LEVEL_READS_OPS")
  fi
  # The hold arm's scheduled change (step-response runs, diagnostic only).
  if [[ "$1" == hold && -n "$HOLD_APPLY_AT_OP" ]]; then
    learner_flag+=(--apply-at-op "$HOLD_APPLY_AT_OP" --apply-m "$HOLD_APPLY_M")
    [[ -z "$HOLD_APPLY_K0" ]] || learner_flag+=(--apply-k0 "$HOLD_APPLY_K0")
  fi
  if [[ "$1" == hold && -n "$HOLD_APPLY_SCHEDULE" ]]; then
    learner_flag+=(--apply-schedule "$HOLD_APPLY_SCHEDULE")
  fi
  if [[ "$1" == hold && -n "$HOLD_K0_CAP" ]]; then
    learner_flag+=(--hold-k0-cap "$HOLD_K0_CAP")
  fi
  "$PYTHON" "$LIB/plugin_config.py" --arm "$1" \
    --objective-mode "$CONTROLLER_OBJECTIVE_MODE" --family "$WORKLOAD_FAMILY" \
    --bounds "$ACTION_BOUNDS_FILE" --settings "$CONTROLLER_RULES_FILE" \
    ${prices_flag[@]+"${prices_flag[@]}"} --admission config/admission_test.json \
    --decision-log "$(dirname "$2")/decisions.jsonl" \
    --transition-log "$(dirname "$2")/transitions.jsonl" \
    --output "$2" ${placeholder_flag[@]+"${placeholder_flag[@]}"} \
    ${learner_flag[@]+"${learner_flag[@]}"}
}
# The config's identity: every value except where its logs and weights go,
# the learner's seed, which varies by repeat as db_bench's does, and the
# per-level read log's keys, which only add log lines (LEVEL_READS: a run
# with it on pools with one without).
plugin_config_sha256() {  # $1=config
  "$PYTHON" - "$1" <<'PY'
import hashlib, json, sys
config = json.load(open(sys.argv[1]))
for key in ("decision_log", "transition_log", "weights_path", "seed",
            "level_reads", "level_reads_ops"):
    config.pop(key, None)
print(hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest())
PY
}
if (( CONTROLLER_MATRIX )); then
  plugin_check_dir="$(mktemp -d)"
  for arm in $EXPERIMENT_ARMS; do
    is_controller_arm "$arm" || continue
    compose_plugin_config "$arm" "$plugin_check_dir/$arm/plugin_config.json" \
      || { rm -rf "$plugin_check_dir"; exit 1; }
  done
  rm -rf "$plugin_check_dir"
fi

for integer in $WORKLOAD_SIZES_M $SIZE_RATIOS "$REPEATS"; do
  [[ "$integer" =~ ^[0-9]+$ ]] || {
    echo "Workload sizes and T values must be positive integers: $integer" >&2
    exit 1
  }
done
[[ "$WORKLOAD_PROFILE" =~ ^[A-Za-z0-9_.-]+$ ]] || {
  echo "WORKLOAD_PROFILE must contain only letters, digits, dot, dash, or underscore." >&2
  exit 1
}
for ratio in $SIZE_RATIOS; do
  (( ratio > 1 )) || { echo "T must be greater than one: $ratio" >&2; exit 1; }
done
[[ "$DISABLE_WAL" =~ ^[01]$ ]] || {
  echo "DISABLE_WAL must be 0 or 1; got: $DISABLE_WAL" >&2
  exit 1
}
LONG_MATRIX=0
for size_m in $WORKLOAD_SIZES_M; do
  (( size_m <= PREFLIGHT_SHORT_RUN_MAX_M )) || LONG_MATRIX=1
done
# PREREGISTRATION D-27 §4: a run on a preloaded tree opens a checked copy of
# the tree 31 archived, and loads nothing itself (LOAD_PERCENT 0; the tree's
# keys are --num). The tree fixes T, the geometry and the L0 triggers, so the
# run must name the same; it was built by this db_bench, and its archive
# still has its identity.
TREE_MODE=0
TREE_FINGERPRINT=""
TREE_KEYS="" TREE_SEED="" TREE_SHA256=""
if [[ -n "$TREE_DIR" ]]; then
  TREE_MODE=1
  [[ "$TREE_DIR" = /* ]] || TREE_DIR="$PROJECT_ROOT/$TREE_DIR"
  [[ -n "$SUITE_WORKLOAD" ]] || {
    echo "TREE_DIR runs a suite workload (D-29 §2): set SUITE_WORKLOAD." >&2
    exit 1
  }
  [[ "$(wc -w <<< "$SIZE_RATIOS")" == 1 ]] || {
    echo "A tree has one T; give SIZE_RATIOS one value." >&2
    exit 1
  }
  mapfile -t tree_values < <("$PYTHON" "$LIB/tree_identity.py" match \
    "$TREE_DIR" --dbbench-sha256 "$DBBENCH_SHA256" \
    --option size_ratio="$SIZE_RATIOS" \
    --option write_buffer_size="$WRITE_BUFFER_SIZE" \
    --option target_file_size_base="$TARGET_FILE_SIZE" \
    --option max_bytes_for_level_base="$MAX_BYTES_FOR_LEVEL_BASE" \
    --option num_levels="$NUM_LEVELS" \
    --option level0_file_num_compaction_trigger="$L0_COMPACTION_TRIGGER" \
    --option level0_slowdown_writes_trigger="$L0_SLOWDOWN_TRIGGER" \
    --option level0_stop_writes_trigger="$L0_STOP_TRIGGER" \
    --option compaction_pri="$COMPACTION_PRIORITY" \
    --option key_size="$KEY_SIZE" --option value_size="$VALUE_SIZE" \
    --option block_size="$BLOCK_SIZE" --option bloom_bits="$BLOOM_BITS")
  [[ "${#tree_values[@]}" == 3 ]] || exit 1
  TREE_KEYS="${tree_values[0]}" TREE_SEED="${tree_values[1]}"
  TREE_SHA256="${tree_values[2]}"
  TREE_FINGERPRINT=":tree${TREE_KEYS}-${TREE_SEED}-${TREE_SHA256}"
  LOAD_PERCENT=0
elif [[ -n "$SUITE_WORKLOAD" ]] && (( LONG_MATRIX )); then
  echo "A long suite run starts from its setting's preloaded tree (D-27):" \
       "set TREE_DIR (preload_tree.sh builds it)." >&2
  exit 1
fi
# C5 (2026-12-14): a tree run's copy read into RAM before db_bench opens it.
PREWARM_FINGERPRINT=""
case "$PREWARM_TREE_COPY" in
  0) ;;
  1) (( TREE_MODE )) || {
       echo "PREWARM_TREE_COPY=1 prewarms a tree's copy: set TREE_DIR." >&2
       exit 1
     }
     PREWARM_FINGERPRINT=":prewarm1" ;;
  *) echo "PREWARM_TREE_COPY must be 0 or 1, not $PREWARM_TREE_COPY." >&2
     exit 1 ;;
esac
# 2026-12-16: the copy flushed before the run; the machine sampled beside it.
[[ "$ISOLATE_TREE_COPY" == 0 || "$ISOLATE_TREE_COPY" == 1 ]] || {
  echo "ISOLATE_TREE_COPY must be 0 or 1." >&2
  exit 1
}
[[ "$SYNC_TREE_COPY" == 0 || "$SYNC_TREE_COPY" == 1 ]] || {
  echo "SYNC_TREE_COPY must be 0 or 1, not $SYNC_TREE_COPY." >&2
  exit 1
}
[[ "$SYS_SAMPLER" == 0 || "$SYS_SAMPLER" == 1 ]] || {
  echo "SYS_SAMPLER must be 0 or 1, not $SYS_SAMPLER." >&2
  exit 1
}
for sample_seconds in "$SYS_SAMPLE_INTERVAL_SECONDS" "$SYS_SAMPLE_AFTER_MEASURE_SECONDS"; do
  [[ "$sample_seconds" =~ ^[0-9]+([.][0-9]+)?$ ]] || {
    echo "SYS_SAMPLE_INTERVAL_SECONDS and SYS_SAMPLE_AFTER_MEASURE_SECONDS must be" \
         "numbers of seconds; got: $sample_seconds" >&2
    exit 1
  }
done
[[ "$SYS_SAMPLE_INTERVAL_SECONDS" =~ [1-9] ]] || {
  echo "SYS_SAMPLE_INTERVAL_SECONDS must be above 0." >&2
  exit 1
}
if (( ! TREE_MODE )); then
(( LOAD_PERCENT > 0 && LOAD_PERCENT < 100 )) || {
  echo "LOAD_PERCENT must be between 1 and 99." >&2
  exit 1
}
fi
if (( L0_SLOWDOWN_TRIGGER < L0_COMPACTION_TRIGGER ||
      L0_STOP_TRIGGER < L0_SLOWDOWN_TRIGGER )); then
  echo "Require compaction trigger <= slowdown trigger <= stop trigger." >&2
  exit 1
fi
[[ "$MIXGRAPH_DECOUPLE_QUERY" =~ ^[01]$ && "$MIXGRAPH_DECOUPLE_SIZES" =~ ^[01]$ ]] || {
  echo "MIXGRAPH_DECOUPLE_QUERY and MIXGRAPH_DECOUPLE_SIZES must be 0 or 1." >&2
  exit 1
}
# Plain decimals: both reach the fingerprint as written.
[[ "$MIX_INSERT_RATIO" =~ ^[0-9]+(\.[0-9]+)?$ && "$MIX_PHASE_MIXES" =~ ^[0-9.:\;]*$ ]] || {
  echo "MIX_INSERT_RATIO must be a plain decimal and MIX_PHASE_MIXES" \
       "get:put:seek[:insert] phases joined by \";\"." >&2
  exit 1
}
# The mix sums to one, with inserts; phases (W5) give the mix themselves.
# Inserts and phases need what db_bench requires of them (fork 5eff2f075),
# refused here rather than when the run starts.
"$PYTHON" - "$MIX_GET_RATIO" "$MIX_PUT_RATIO" "$MIX_SEEK_RATIO" \
  "$MIX_INSERT_RATIO" "$MIX_PHASE_MIXES" "$WORKLOAD_SKEW" "$THREADS" \
  "$KEY_SIZE" <<'PY' || exit 1
import sys
get, put, seek, insert = (float(v) for v in sys.argv[1:5])
phases, skew, threads, key_size = sys.argv[5], *map(int, sys.argv[6:9])
inserts = insert > 0
if phases:
    if any((get, put, seek, insert)):
        raise SystemExit("with MIX_PHASE_MIXES the phases give the mix: the "
                         "MIX_*_RATIO values and MIX_INSERT_RATIO must be 0")
    if threads != 1:
        raise SystemExit("MIX_PHASE_MIXES needs THREADS=1")
    for number, phase in enumerate(phases.split(";"), 1):
        try:
            values = [float(v) for v in phase.split(":")]
        except ValueError:
            values = []
        if len(values) not in (3, 4) or any(v < 0 for v in values):
            raise SystemExit(f"MIX_PHASE_MIXES phase {number}: want "
                             f"get:put:seek[:insert], got {phase!r}")
        if abs(sum(values) - 1.0) > 1e-6:
            raise SystemExit(f"MIX_PHASE_MIXES phase {number}: the ratios "
                             f"sum to {sum(values)}, not one")
        inserts |= len(values) == 4 and values[3] > 0
else:
    total = get + put + seek + insert
    if abs(total - 1.0) > 1e-6:
        raise SystemExit(f"mix ratios must sum to one; got {total}")
if inserts and (skew != 0 or threads != 1 or key_size < 17):
    raise SystemExit("inserts of new keys need uniform keys (WORKLOAD_SKEW=0), "
                     "THREADS=1 and KEY_SIZE >= 17")
PY
# One spelling of no inserts, for the fingerprint and db_bench's flags.
[[ ! "$MIX_INSERT_RATIO" =~ ^0+(\.0+)?$ ]] || MIX_INSERT_RATIO=0

# PREREGISTRATION D-29 §1: a long suite run has the suite's run shape and
# geometry, runs under the memory cap, and starts from a tree of the suite's
# preload. Short runs (the preflight's) may differ.
if [[ -n "$SUITE_WORKLOAD" ]] && (( LONG_MATRIX )); then
  for pair in WORKLOAD_SIZES_M:SUITE_RUN_OPERATIONS_M \
      WRITE_BUFFER_SIZE:SUITE_WRITE_BUFFER_SIZE \
      TARGET_FILE_SIZE:SUITE_TARGET_FILE_SIZE \
      BLOCK_CACHE_SIZE:SUITE_BLOCK_CACHE_SIZE OPEN_FILES:SUITE_OPEN_FILES \
      RUN_MEMORY_MAX:SUITE_MEMORY_MAX TREE_KEYS:SUITE_PRELOAD_KEYS; do
    name="${pair%%:*}" wanted="${pair##*:}"
    [[ "${!name}" == "${!wanted}" ]] || {
      echo "A long suite run has $name ${!wanted} (D-29 §1, config.sh's" \
           "$wanted); got '${!name}'." >&2
      exit 1
    }
  done
fi
# The family's contract entry, where it lists values, must match the run;
# and D-29 §6: a long suite run needs the contract edit that lists its
# family as a suite workload (decoupled query and sizes), unless diagnostic.
if [[ -n "$SUITE_WORKLOAD" ]]; then
  PYTHONPATH="$LIB" "$PYTHON" - config/research_objective_contract.json "$WORKLOAD_FAMILY" \
    "$LONG_MATRIX" "$DIAGNOSTIC_RUN" "$MIX_GET_RATIO" "$MIX_PUT_RATIO" \
    "$MIX_SEEK_RATIO" "$MIX_INSERT_RATIO" "$MIX_PHASE_MIXES" "$WORKLOAD_SKEW" \
    "$KEYRANGE_NUM" "$KEYRANGE_DIST_A" "$KEYRANGE_DIST_B" "$KEYRANGE_DIST_C" \
    "$KEYRANGE_DIST_D" "$KEY_DIST_A" "$KEY_DIST_B" \
    "$MIXGRAPH_DECOUPLE_QUERY" "$MIXGRAPH_DECOUPLE_SIZES" <<'PY' || exit 1
import json, sys
import research_objective
(path, family, long_matrix, diagnostic, get, put, seek, insert, phases, skew,
 range_num, range_a, range_b, range_c, range_d, key_a, key_b, query,
 sizes) = sys.argv[1:]
skew = int(skew)
run = {
    "mix_get_ratio": float(get), "mix_put_ratio": float(put),
    "mix_seek_ratio": float(seek), "mix_insert_ratio": float(insert),
    "phase_mixes": [[float(v) for v in p.split(":")]
                    for p in phases.split(";")] if phases else [],
    "keyrange_num": int(range_num) if skew == 1 else 1,
    "keyrange_dist": ([float(v) for v in (range_a, range_b, range_c, range_d)]
                      if skew == 1 else [0.0] * 4),
    "key_dist_a": float(key_a) if skew else 0.0,
    "key_dist_b": float(key_b) if skew else 0.0,
    "decouple_query": query == "1", "decouple_sizes": sizes == "1",
}


def same(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, list) or isinstance(b, list):
        return (isinstance(a, list) and isinstance(b, list) and
                len(a) == len(b) and all(map(same, a, b)))
    return abs(float(a) - float(b)) <= 1e-12


contract = json.load(open(path))
entry = contract["workloads"].get(family)
if isinstance(entry, dict):
    wrong = [f"{k} {run[k]} (contract: {entry[k]})" for k in run
             if k in entry and not same(run[k], entry[k])]
    if wrong:
        raise SystemExit(f"Workload {family} differs from its contract entry: "
                         + "; ".join(wrong))
if (not research_objective.suite_workload_listed(contract, family) and
        long_matrix == "1" and diagnostic != "1"):
    raise SystemExit(
        f"PREREGISTRATION D-29 §6: the contract does not list {family} as a "
        "suite workload yet (decouple_query and decouple_sizes true); that "
        "edit needs the owner's go. Until then a suite run is short, or "
        "diagnostic (DIAGNOSTIC_RUN=1).")
PY
fi
# The memory cap (D-29 §1), as systemd-run's MemoryMax on a scope around the
# copy and db_bench; tried once now, so a node without a user manager fails
# here rather than at the first run.
MEMORY_SCOPE=()
if [[ -n "$RUN_MEMORY_MAX" ]]; then
  [[ "$RUN_MEMORY_MAX" =~ ^[0-9]+[KMGT]?$ ]] || {
    echo "RUN_MEMORY_MAX must be a size such as 32G; got: $RUN_MEMORY_MAX" >&2
    exit 1
  }
  export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  MEMORY_SCOPE=(systemd-run --user --scope -q -p MemoryMax="$RUN_MEMORY_MAX" --)
  "${MEMORY_SCOPE[@]}" true || {
    echo "systemd-run could not start a scope with MemoryMax=$RUN_MEMORY_MAX;" \
         "is there a user manager (loginctl enable-linger $(id -un))?" >&2
    exit 1
  }
fi
# D-29 §1: open files -1 keeps every table open, so the soft open-file limit
# goes to the hard one, and a run refuses to start below 100,000 (tmux on
# node C gave 1,024, and db_bench died with "Too many open files").
OPEN_FILE_LIMIT_SET=0
if [[ -n "$SUITE_WORKLOAD" || "$OPEN_FILES" == -1 ]]; then
  ulimit -n "$(ulimit -Hn)" 2>/dev/null || true
  open_file_limit="$(ulimit -n)"
  [[ "$open_file_limit" == unlimited ]] || (( open_file_limit >= 100000 )) || {
    echo "The open-file limit is $open_file_limit; open files -1 needs at" \
         "least 100,000 (ulimit -Hn is $(ulimit -Hn))." >&2
    exit 1
  }
  OPEN_FILE_LIMIT_SET=1
fi

# PREREGISTRATION D-16 §2: a long Programme 1 run loads D-16's keys, so
# every such arm settles the tree the admission test and the prices measured;
# only mixgraph grows. Short runs are exempt, as above. A run on a preloaded
# tree loads nothing; D-29 §1 sets its tree's keys (checked above).
programme1_load=""
for arm in $EXPERIMENT_ARMS; do
  (( ! TREE_MODE )) || break
  for size_m in $WORKLOAD_SIZES_M; do
    (( size_m > PREFLIGHT_SHORT_RUN_MAX_M )) || continue
    programme1_load="${programme1_load:-$(programme1_load_operations)}"
    if (( size_m * 1000000 * LOAD_PERCENT / 100 != programme1_load )); then
      echo "A ${size_m}M run at LOAD_PERCENT=$LOAD_PERCENT loads" \
           "$(( size_m * 1000000 * LOAD_PERCENT / 100 )) keys; long Programme 1" \
           "arms must load $programme1_load (D-16 §2: pass a rung's size and" \
           "load percent from config/admission_test.json)." >&2
      exit 1
    fi
  done
  break
done

# No long run without a passed preflight matching this db_bench and this code
# (CLAUDE.md "Tests", plan §6.4). Every long-run driver comes through here.
# Runs no larger than PREFLIGHT_SHORT_RUN_MAX_M million operations are the
# preflight's own and debugging runs, and are exempt.
# ponytail: a per-run size cap, not a wall-time cap; a matrix of many short
# runs is exempt. Count total operations if that is ever abused.
# With controller/ present the plugin's hash is part of the marker (13 binds
# the library it built), so a rebuilt or deleted plugin is refused too.
plugin_args=()
if [[ -d controller ]]; then plugin_args=(--plugin "$CONTROLLER_PLUGIN"); fi
# A suite workload's run needs the preflight's suite step too (D-29).
[[ -z "$SUITE_WORKLOAD" ]] || plugin_args+=(--suite)
for size_m in $WORKLOAD_SIZES_M; do
  if (( size_m > PREFLIGHT_SHORT_RUN_MAX_M )); then
    "$PYTHON" "$LIB/preflight_marker.py" check \
      --marker "$PREFLIGHT_MARKER" --db-bench "$DB_BENCH" \
      ${plugin_args[@]+"${plugin_args[@]}"} \
      --arms "$EXPERIMENT_ARMS" || {
      echo "Refusing a ${size_m}M run without a matching preflight;" \
           "run 01_preflight.sh first." >&2
      exit 7
    }
    break
  fi
done

[[ -z "$SESSION_ID" || "$SESSION_ID" =~ ^[A-Za-z0-9_.-]+$ ]] || {
  echo "SESSION_ID must be letters, digits, dot, dash or underscore: $SESSION_ID" >&2
  exit 1
}
if [[ -e "$RESULTS_ROOT" && "$RESUME" != "1" ]]; then
  echo "Results already exist: $RESULTS_ROOT" >&2
  echo "Choose another RESULTS_ROOT or set RESUME=1." >&2
  exit 1
fi
mkdir -p "$RESULTS_ROOT" "$DB_ROOT"
RESULTS_ROOT="$(cd "$RESULTS_ROOT" && pwd)"
DB_ROOT="$(cd "$DB_ROOT" && pwd)"
case "$DB_ROOT" in
  /|"$PROJECT_ROOT"|"$PROJECT_ROOT"/)
    echo "Unsafe DB_ROOT: $DB_ROOT" >&2
    exit 1
    ;;
esac

strays="$(ps -eo pid=,comm=,args= 2>/dev/null | awk -v self="$$" '
  $1 == self { next }
  $2 == "db_bench" { print $1" "$2; next }
')"
if [[ -n "$strays" && "${ALLOW_CONCURRENT_RUNS:-0}" != "1" ]]; then
  echo "Another db_bench is running:" >&2
  echo "$strays" | sed 's/^/  /' >&2
  echo "Stop it, or deliberately set ALLOW_CONCURRENT_RUNS=1." >&2
  exit 3
fi

# A resumed matrix stays in its session and under its prices (CMP-8,
# OBJ-2): arms of one RESULTS_ROOT are paired with each other.
# Both are plain words, so printf %q wrote them bare ('' when empty).
recorded() {  # $1=variable in effective_config.env
  local value
  value="$(sed -n "s/^$1=//p" "$RESULTS_ROOT/effective_config.env" | tail -n 1)"
  [[ "$value" == "''" ]] || printf '%s' "$value"
}
recorded_session="" recorded_prices="" recorded_contract=""
if [[ -f "$RESULTS_ROOT/effective_config.env" ]]; then
  recorded_session="$(recorded SESSION_ID)"
  recorded_prices="$(recorded PRICES_SHA256)"
  recorded_contract="$(recorded RESEARCH_OBJECTIVE_SHA256)"
  recorded_diagnostic="$(recorded DIAGNOSTIC_RUN)"
fi
if [[ -z "$SESSION_ID" ]]; then
  SESSION_ID="${recorded_session:-$RUN_NAME}"
elif [[ -n "$recorded_session" && "$SESSION_ID" != "$recorded_session" ]]; then
  echo "$RESULTS_ROOT was session $recorded_session, not $SESSION_ID." >&2
  exit 1
fi
[[ "$SESSION_ID" =~ ^[A-Za-z0-9_.-]+$ ]] || {
  echo "SESSION_ID must be letters, digits, dot, dash or underscore: $SESSION_ID" >&2
  exit 1
}
if [[ -n "$recorded_contract" && "$recorded_contract" != "$RESEARCH_OBJECTIVE_SHA256" ]]; then
  echo "$RESULTS_ROOT ran under another contract ($recorded_contract);" \
       "an amended contract starts a new matrix." >&2
  exit 1
fi
# D-22 (j): one matrix is diagnostic or not, never both.
if [[ -n "${recorded_diagnostic:-}" && "$recorded_diagnostic" != "$DIAGNOSTIC_RUN" ]]; then
  echo "$RESULTS_ROOT ran with DIAGNOSTIC_RUN=$recorded_diagnostic, now" \
       "$DIAGNOSTIC_RUN; resume it the same way." >&2
  exit 1
fi
if [[ -f "$RESULTS_ROOT/effective_config.env" && "$recorded_prices" != "$PRICES_SHA256" ]] &&
   grep -q '^PRICES_SHA256=' "$RESULTS_ROOT/effective_config.env"; then
  echo "$RESULTS_ROOT ran under prices ${recorded_prices:-none}, now" \
       "${PRICES_SHA256:-none}; resume under the same prices file." >&2
  exit 1
fi
# One results folder is one workload on one tree (D-27 §1, D-29 §2).
for name in SUITE_WORKLOAD TREE_SHA256; do
  if [[ -f "$RESULTS_ROOT/effective_config.env" ]] &&
     grep -q "^$name=" "$RESULTS_ROOT/effective_config.env" &&
     [[ "$(recorded "$name")" != "${!name}" ]]; then
    echo "$RESULTS_ROOT ran with $name=$(recorded "$name"), now" \
         "${!name:-none}; resume it the same way." >&2
    exit 1
  fi
done

cp "$LIB/config.sh" "$RESULTS_ROOT/config.sh"
{
  printf 'WORKLOAD_SIZES_M=%q\n' "$WORKLOAD_SIZES_M"
  printf 'WORKLOAD_PROFILE=%q\n' "$WORKLOAD_PROFILE"
  printf 'SIZE_RATIOS=%q\n' "$SIZE_RATIOS"
  printf 'EXPERIMENT_ARMS=%q\n' "$EXPERIMENT_ARMS"
  printf 'REPEATS=%q\n' "$REPEATS"
  printf 'LOAD_PERCENT=%q\n' "$LOAD_PERCENT"
  printf 'MIX_GET_RATIO=%q\n' "$MIX_GET_RATIO"
  printf 'MIX_PUT_RATIO=%q\n' "$MIX_PUT_RATIO"
  printf 'MIX_SEEK_RATIO=%q\n' "$MIX_SEEK_RATIO"
  printf 'SCAN_LENGTH=%q\n' "$SCAN_LENGTH"
  printf 'KEY_SIZE=%q\n' "$KEY_SIZE"
  printf 'VALUE_SIZE=%q\n' "$VALUE_SIZE"
  printf 'WRITE_BUFFER_SIZE=%q\n' "$WRITE_BUFFER_SIZE"
  printf 'TARGET_FILE_SIZE=%q\n' "$TARGET_FILE_SIZE"
  printf 'MAX_BYTES_FOR_LEVEL_BASE=%q\n' "$MAX_BYTES_FOR_LEVEL_BASE"
  printf 'NUM_LEVELS=%q\n' "$NUM_LEVELS"
  printf 'MAX_BACKGROUND_JOBS=%q\n' "$MAX_BACKGROUND_JOBS"
  printf 'BLOCK_CACHE_SIZE=%q\n' "$BLOCK_CACHE_SIZE"
  printf 'BLOCK_SIZE=%q\n' "$BLOCK_SIZE"
  printf 'BLOOM_BITS=%q\n' "$BLOOM_BITS"
  printf 'DISABLE_WAL=%q\n' "$DISABLE_WAL"
  printf 'L0_COMPACTION_TRIGGER=%q\n' "$L0_COMPACTION_TRIGGER"
  printf 'L0_SLOWDOWN_TRIGGER=%q\n' "$L0_SLOWDOWN_TRIGGER"
  printf 'L0_STOP_TRIGGER=%q\n' "$L0_STOP_TRIGGER"
  printf 'COMPACTION_PRIORITY=%q\n' "$COMPACTION_PRIORITY"
  printf 'DBBENCH_SEED=%q\n' "$DBBENCH_SEED"
  printf 'THREADS=%q\n' "$THREADS"
  printf 'ALTERNATE_ARM_ORDER=%q\n' "$ALTERNATE_ARM_ORDER"
  printf 'WORKLOAD_SKEW=%q\n' "$WORKLOAD_SKEW"
  printf 'SETTLE_HOLD_SECONDS=%q\n' "$SETTLE_HOLD_SECONDS"
  printf 'SESSION_ID=%q\n' "$SESSION_ID"
  printf 'PRICES_SHA256=%q\n' "$PRICES_SHA256"
  printf 'DIAGNOSTIC_RUN=%q\n' "$DIAGNOSTIC_RUN"
  printf 'RESEARCH_OBJECTIVE_SHA256=%q\n' "$RESEARCH_OBJECTIVE_SHA256"
  printf 'PRICES_FILE=%q\n' "$PRICES_FILE"
  printf 'SUITE_WORKLOAD=%q\n' "$SUITE_WORKLOAD"
  printf 'MIX_INSERT_RATIO=%q\n' "$MIX_INSERT_RATIO"
  printf 'MIX_PHASE_MIXES=%q\n' "$MIX_PHASE_MIXES"
  printf 'MIXGRAPH_DECOUPLE_QUERY=%q\n' "$MIXGRAPH_DECOUPLE_QUERY"
  printf 'MIXGRAPH_DECOUPLE_SIZES=%q\n' "$MIXGRAPH_DECOUPLE_SIZES"
  printf 'TREE_DIR=%q\n' "$TREE_DIR"
  printf 'TREE_SHA256=%q\n' "$TREE_SHA256"
  printf 'PREWARM_TREE_COPY=%q\n' "$PREWARM_TREE_COPY"
  printf 'SYNC_TREE_COPY=%q\n' "$SYNC_TREE_COPY"
  printf 'ISOLATE_TREE_COPY=%q\n' "$ISOLATE_TREE_COPY"
  printf 'SYS_SAMPLER=%q\n' "$SYS_SAMPLER"
  printf 'SYS_SAMPLE_INTERVAL_SECONDS=%q\n' "$SYS_SAMPLE_INTERVAL_SECONDS"
  printf 'SYS_SAMPLE_AFTER_MEASURE_SECONDS=%q\n' "$SYS_SAMPLE_AFTER_MEASURE_SECONDS"
  printf 'RUN_MEMORY_MAX=%q\n' "$RUN_MEMORY_MAX"
  printf 'OPEN_FILES=%q\n' "$OPEN_FILES"
} > "$RESULTS_ROOT/effective_config.env"
INDEX="$RESULTS_ROOT/arms.tsv"
if [[ ! -f "$INDEX" ]]; then
  printf 'size\tT\trepeat\tarm\tstatus\tresult_directory\n' > "$INDEX"
fi

if (( ! OPEN_FILE_LIMIT_SET )); then
  fd_hard="$(ulimit -Hn 2>/dev/null || echo 1024)"
  [[ "$fd_hard" == "unlimited" ]] && fd_hard=65536
  (( fd_hard > 65536 )) && fd_hard=65536
  ulimit -n "$fd_hard" 2>/dev/null || true
fi

dbbench_shared_flags
COMMON=("${DBBENCH_COMMON[@]}")

sst_bytes() {  # $1=database directory
  find "$1" -maxdepth 1 -type f -name '*.sst' -printf '%s\n' 2>/dev/null |
    awk '{total += $1} END {printf "%.0f\n", total + 0}'
}

# The run's MANIFEST (owner, 2026-10-16: "keep each run's manifest"):
# RocksDB's record of every file added and removed, from the version written
# at open (the tree's files, in tree mode) to the run's end, so the file list
# at any point of the run can be rebuilt afterwards. Copied before the space
# measurement, whose reopen starts a new MANIFEST and deletes this one. One
# file covers the run while it stays under max_manifest_file_size (1 GiB).
keep_run_manifest() {  # $1=database directory, $2=result directory
  local manifest
  manifest="$(head -n 1 "$1/CURRENT" 2>/dev/null || true)"
  if [[ "$manifest" == MANIFEST-* && -f "$1/$manifest" ]]; then
    cp "$1/$manifest" "$2/$manifest"
  else
    echo "[manifest] no live MANIFEST in $1; none kept for $2" >&2
  fi
}

check_log() {  # $1=exit status, $2=log
  local status="$1" log="$2"
  if [[ "$status" -eq 0 ]] &&
      ! grep -qiE '^(put|get|seek|open) error:|IO error:|Corruption:' "$log"; then
    return 0
  fi
  echo "db_bench failed; inspect $log" >&2
  grep -iE '^RL_SETTLED|error:|IO error:|Corruption:|Too many open files' "$log" |
    head -10 >&2 || true
  return 1
}

TRAINER_PID=""
# The turn trainer (rl_agent/learner/turn_trainer.py, controller/turn.h) on
# CONTROLLER_CPUS: cold every run; it prices each turn line on the host log
# while db_bench runs and stops after the plugin's stop line.
# SYS_SAMPLER (2026-12-16): lib/sys_sampler.py beside the run, from before the
# tree's copy until SYS_SAMPLE_AFTER_MEASURE_SECONDS into the measured phase;
# it stops on its own (window done, run ended, 30 min) and is stopped by PID.
start_sys_sampler() {  # result dir, db dir
  SYS_SAMPLER_PID=""
  (( SYS_SAMPLER )) || return 0
  ${SAMPLER_LAUNCHER[@]+"${SAMPLER_LAUNCHER[@]}"} "$PYTHON" "$LIB/sys_sampler.py" \
    --out "$1/sys_samples.jsonl" --db-dir "$2" --host-log "$1/host_log.jsonl" \
    --interval "$SYS_SAMPLE_INTERVAL_SECONDS" \
    --after-measure "$SYS_SAMPLE_AFTER_MEASURE_SECONDS" \
    --cpus "$DBBENCH_CPUS" --controller-cpus "$CONTROLLER_CPUS" \
    > "$1/sys_sampler.out" 2>&1 &
  SYS_SAMPLER_PID=$!
}
stop_sys_sampler() {  # by PID, never by name; a sampler failure fails no run
  [[ -n "$SYS_SAMPLER_PID" ]] || return 0
  kill -TERM "$SYS_SAMPLER_PID" 2>/dev/null || true
  wait "$SYS_SAMPLER_PID" 2>/dev/null || true
  SYS_SAMPLER_PID=""
}
start_turn_trainer() {  # result dir
  local dir settings="$TURN_SETTINGS_FILE"
  dir="$(cd "$1" && pwd)"
  [[ "$settings" = /* ]] || settings="$PROJECT_ROOT/$settings"
  TRAINER_PID=""
  TRAINER_SUMMARY="turn_trainer_summary.json"
  (
    cd "$PROJECT_ROOT/rl_agent" &&
    exec ${CONTROLLER_LAUNCHER[@]+"${CONTROLLER_LAUNCHER[@]}"} "$PYTHON" -m learner.turn_trainer \
      --plugin-config "$dir/plugin_config.json" \
      --decisions "$dir/decisions.jsonl" --host-log "$dir/host_log.jsonl" \
      --weights "$dir/weights.bin" --settings "$settings" \
      --log "$dir/turn_trainer.jsonl" --summary "$dir/turn_trainer_summary.json" \
      --archive "$dir/weights"
  ) > "$dir/turn_trainer.out" 2>&1 &
  TRAINER_PID=$!
}
stop_trainer() {  # result dir; waits by PID, never by name
  local dir="$1" waited=0 status=0
  [[ -n "$TRAINER_PID" ]] || return 0
  while kill -0 "$TRAINER_PID" 2>/dev/null &&
      (( waited < LEARNER_STOP_TIMEOUT_SECONDS )); do
    sleep 1; waited=$(( waited + 1 ))
  done
  if kill -0 "$TRAINER_PID" 2>/dev/null; then
    echo "[trainer] still running after ${waited}s; sending SIGTERM" >&2
    kill -TERM "$TRAINER_PID" 2>/dev/null || true
    sleep 30
    kill -KILL "$TRAINER_PID" 2>/dev/null || true
  fi
  wait "$TRAINER_PID" || status=$?
  TRAINER_PID=""
  (( status == 0 )) && [[ -f "$dir/${TRAINER_SUMMARY:-turn_trainer_summary.json}" ]] || return 1
}

evict_run_logs() {
  if (( ISOLATE_TREE_COPY )); then
    "$PYTHON" "$LIB/prewarm_db.py" --evict --allow-no-tables "$1" ||
      echo "[evict] warning: could not evict log cache in $1" >&2
  fi
}

evict_kept_db() {
  if (( ISOLATE_TREE_COPY )) && [[ -d "$1" ]]; then
    "$PYTHON" "$LIB/prewarm_db.py" --evict --allow-no-tables "$1" ||
      echo "[evict] warning: could not evict db cache in $1" >&2
  fi
}

run_arm() {  # $1=size in millions, $2=T, $3=arm, $4=repeat
  local size_m="$1" ratio="$2" arm="$3" repeat="$4"
  local size_label="${size_m}M"
  local repeat_path=""
  if (( REPEATS > 1 )); then
    repeat_path="repeat-$(printf '%02d' "$repeat")/"
  fi
  local result_dir="$RESULTS_ROOT/$size_label/T${ratio}/${repeat_path}${arm}"
  local db_dir="$DB_ROOT/$size_label/T${ratio}/${repeat_path}${arm}"
  if [[ -f "$result_dir/COMPLETED" && "$RESUME" == "1" ]]; then
    echo "[skip] $size_label T=$ratio $arm"
    return
  fi
  if [[ -f "$result_dir/UNSETTLED" && "$RESUME" == "1" ]]; then
    echo "[skip] $size_label T=$ratio $arm (unsettled, invalid)"
    return
  fi
  if [[ -e "$result_dir" ]]; then
    echo "Partial result exists: $result_dir" >&2
    echo "Inspect or remove that arm before resuming." >&2
    exit 1
  fi
  # Every run starts on a freshly trimmed SSD (owner, 2026-11-08; config.sh):
  # after the previous run's database is gone, before this one's tree is
  # copied. A failed TRIM stops the matrix before the arm leaves anything.
  local ssd_trim_line
  if ! ssd_trim_line="$(ssd_trim "$DB_ROOT")"; then
    echo "SSD TRIM before $size_label T=$ratio $arm failed: $ssd_trim_line" >&2
    echo "Every run starts on a trimmed SSD; fix sudo or fstrim, or set" \
         "SSD_TRIM=0 (the run then records ssd_trim=off)." >&2
    exit 9
  fi
  echo "[trim] $ssd_trim_line"
  mkdir -p "$result_dir" "$(dirname "$db_dir")"
  if [[ -e "$db_dir" ]]; then
    echo "Database path already exists: $db_dir" >&2
    exit 1
  fi
  # On a tree, the copy creates the database folder (below).
  (( TREE_MODE )) || mkdir -p "$db_dir"

  local total_ops=$(( size_m * 1000000 ))
  local load_ops=$(( total_ops * LOAD_PERCENT / 100 ))
  local mixed_ops=$(( total_ops - load_ops ))
  local run_seed=$(( DBBENCH_SEED + repeat - 1 ))
  # Every arm settles after the load, before rlresume, and is scored from the
  # first mixgraph operation (PATHWAYS H §5, D-13 §6); every arm writes the
  # host log (plan WP4).
  local multipliers settle_step="settle," multiplier_flag=()
  local MULTIPLIER_FINGERPRINT="" SETTLE_FINGERPRINT=":settle${SETTLE_HOLD_SECONDS}"
  local QBAR_FINGERPRINT="$QBAR_SEGMENT" PRICES_FINGERPRINT="$PRICES_SEGMENT" PLUGIN_FINGERPRINT=""
  local plugin_flag=() plugin_config_sha="" plugin_placeholders="" scan_stride=0 cost_stride=0
  multipliers="$(arm_multipliers "$arm")"
  if [[ -n "$multipliers" ]]; then
    multiplier_flag=(--level_target_multipliers="$multipliers")
    MULTIPLIER_FINGERPRINT=":ltm${multipliers//:/x}"
  fi
  # D-29's generator options, in the fingerprint only when used, so the runs
  # before them keep their identity: decoupling as dec<query><sizes>, the
  # insert ratio, and W5's phases as passed to db_bench, with ":" and ";"
  # written "_" and "~".
  local mix_phases SUITE_FINGERPRINT=""
  mix_phases="$(mix_phases_for "$mixed_ops")"
  [[ "$MIXGRAPH_DECOUPLE_QUERY$MIXGRAPH_DECOUPLE_SIZES" == 00 ]] ||
    SUITE_FINGERPRINT=":dec${MIXGRAPH_DECOUPLE_QUERY}${MIXGRAPH_DECOUPLE_SIZES}"
  [[ "$MIX_INSERT_RATIO" == 0 ]] || SUITE_FINGERPRINT+=":ins${MIX_INSERT_RATIO}"
  [[ -z "$mix_phases" ]] ||
    SUITE_FINGERPRINT+=":ph$(tr ':;' '_~' <<< "$mix_phases")"
  local learner_seed=""
  if is_turn_arm "$arm"; then
    learner_seed=$(( POLICY_SEED_BASE + repeat * 100000 + size_m * 100 + ratio ))
  fi
  if is_controller_arm "$arm"; then
    plugin_placeholders="$(compose_plugin_config "$arm" \
      "$result_dir/plugin_config.json" "$learner_seed")" || exit 1
    [[ -z "$plugin_placeholders" ]] || echo "$plugin_placeholders"
    plugin_config_sha="$(plugin_config_sha256 "$result_dir/plugin_config.json")"
    plugin_flag=(--rl_plugin="$PLUGIN_PATH"
                 --rl_plugin_config="$result_dir/plugin_config.json")
    PLUGIN_FINGERPRINT=":plugin${PLUGIN_SHA256}:pcfg${plugin_config_sha}"
    # Sampled scans travel with the plugin: a native never gets the flag.
    if (( RL_SCAN_SAMPLE_STRIDE > 0 )); then
      scan_stride="$RL_SCAN_SAMPLE_STRIDE"
      plugin_flag+=(--rl_scan_sample_stride="$scan_stride")
      PLUGIN_FINGERPRINT+=":scanstride${scan_stride}"
    fi
    # Sampled foreground timings travel with the plugin too.
    if (( RL_COST_SAMPLE_STRIDE > 0 )); then
      cost_stride="$RL_COST_SAMPLE_STRIDE"
      plugin_flag+=(--rl_cost_sample_stride="$cost_stride")
      PLUGIN_FINGERPRINT+=":coststride${cost_stride}"
    fi
  fi

  local fingerprint
  local effective_l0_compaction="$L0_COMPACTION_TRIGGER"
  local effective_l0_slowdown="$L0_SLOWDOWN_TRIGGER"
  local effective_l0_stop="$L0_STOP_TRIGGER"
  local effective_priority="$COMPACTION_PRIORITY"
  fingerprint="${WORKLOAD_PROFILE}:${size_label}:T${ratio}:k${KEY_SIZE}:v${VALUE_SIZE}:wb${WRITE_BUFFER_SIZE}:sst${TARGET_FILE_SIZE}:block${BLOCK_SIZE}:l1${MAX_BYTES_FOR_LEVEL_BASE}:levels${NUM_LEVELS}:l0-${effective_l0_compaction}-${effective_l0_slowdown}-${effective_l0_stop}:pri${effective_priority}:load${LOAD_PERCENT}:mix${MIX_GET_RATIO}-${MIX_PUT_RATIO}-${MIX_SEEK_RATIO}:scan${SCAN_LENGTH}-${MIX_MAX_SCAN_LENGTH}${SKEW_FINGERPRINT}${POWER_FINGERPRINT}${SUITE_FINGERPRINT}${TREE_FINGERPRINT}${PREWARM_FINGERPRINT}:cache${BLOCK_CACHE_SIZE}:bloom${BLOOM_BITS}:bg${MAX_BACKGROUND_JOBS}:threads${THREADS}:wal${DISABLE_WAL}:dio${USE_DIRECT_IO}${MULTIPLIER_FINGERPRINT}${TTL_FINGERPRINT}${SETTLE_FINGERPRINT}${QBAR_FINGERPRINT}${PRICES_FINGERPRINT}${PLUGIN_FINGERPRINT}:dynamic0:soft${SOFT_PENDING_BYTES}:hard${HARD_PENDING_BYTES}:binary${DBBENCH_SHA256}:objective${RESEARCH_OBJECTIVE_SHA256}"
  if is_turn_arm "$arm"; then
    start_turn_trainer "$result_dir" || exit 5
  fi

  # rlsuspend/rlresume: the RL picker hands the bulk load to native leveled
  # compaction, so every arm reaches mixgraph on the same tree and the
  # controller's first frame is the first measured operation. resetstats:
  # counters and histograms cover the measured phase (mixgraph + drain)
  # only, so W, stalls and latency exclude the load (P1c, 2026-09-20).
  # settle (Programme 1 arms): WaitForCompact, then the h_w hold; the host
  # log's stamps then carry the measured phase, whatever resetstats clears.
  local benchmarks="rlsuspend,filluniquerandom,${settle_step}resetstats,rlresume,mixgraph,waitforcompaction,levelstats,stats"
  local keys="$load_ops" existing_db=0 copy_and_check=() in_scope=() phases_flag=()
  if (( TREE_MODE )); then
    # D-27 §4: check the copy against the tree's identity and clear both
    # caches if the copy is made outside the cap. The tree settles again
    # (a settled tree passes at once, then holds h_w), so the measured phase
    # is the one every Programme 1 arm has; no key is loaded.
    benchmarks="rlsuspend,settle,resetstats,rlresume,mixgraph,waitforcompaction,levelstats,stats"
    keys="$TREE_KEYS" existing_db=1
    # SYNC_TREE_COPY=1 (2026-12-16): the checked copy is flushed to disk before
    # anything reads it, so none of its write-back runs into the measured phase.
    local sync_step=""
    if (( SYNC_TREE_COPY )); then
      sync_step=' && sync -f -- "$2"'
    fi
    local script='cp -a -- "$1" "$2" && "$3" "$4" check "$2" "$5"'"$sync_step"
    local copy_args=(copy-and-check "$TREE_DIR/db" "$db_dir" "$PYTHON" "$LIB/tree_identity.py" "$TREE_SHA256")
    if (( ISOLATE_TREE_COPY )); then
      script+=' && "$3" "$6" --evict --out "$7" "$1" "$2" && shift 7 && exec "$@"'
      copy_and_check=(bash -c "$script" "${copy_args[@]}" "$LIB/prewarm_db.py" "$result_dir/evict.json")
      if (( PREWARM_TREE_COPY )); then
        in_scope=(bash -c '"$1" "$2" "$3" --out "$4" && shift 4 && exec "$@"'
                  prewarm-in-scope "$PYTHON" "$LIB/prewarm_db.py" "$db_dir" "$result_dir/prewarm.json")
      fi
    elif (( PREWARM_TREE_COPY )); then
      # Preserve the legacy command text for comparisons with earlier runs.
      script+=' && "$3" "$6" "$2" --out "$7" && shift 7 && exec "$@"'
      in_scope=(bash -c "$script" "${copy_args[@]}" "$LIB/prewarm_db.py" "$result_dir/prewarm.json")
    else
      script+=' && shift 5 && exec "$@"'
      in_scope=(bash -c "$script" "${copy_args[@]}")
    fi
  fi
  [[ -z "$mix_phases" ]] || phases_flag=(--mix_phases="$mix_phases")
  command=(
    ${copy_and_check[@]+"${copy_and_check[@]}"}
    ${MEMORY_SCOPE[@]+"${MEMORY_SCOPE[@]}"}
    ${in_scope[@]+"${in_scope[@]}"}
    ${DBBENCH_LAUNCHER[@]+"${DBBENCH_LAUNCHER[@]}"}
    "$DB_BENCH"
    --benchmarks="$benchmarks"
    --rl_host_log="$result_dir/host_log.jsonl"
    --rl_settle_hold_seconds="$SETTLE_HOLD_SECONDS"
    ${host_log_stride[@]+"${host_log_stride[@]}"}
    --num="$keys"
    --reads="$mixed_ops"
    "${DBBENCH_WORKLOAD[@]}"
    ${phases_flag[@]+"${phases_flag[@]}"}
    --max_bytes_for_level_multiplier="$ratio"
    --level0_file_num_compaction_trigger="$effective_l0_compaction"
    --level0_slowdown_writes_trigger="$effective_l0_slowdown"
    --level0_stop_writes_trigger="$effective_l0_stop"
    --compaction_pri="$effective_priority"
    --compaction_style=0
    --use_existing_db="$existing_db"
    --stats_interval_seconds=10
    --db="$db_dir"
    --seed="$run_seed"
    "${COMMON[@]}"
    ${multiplier_flag[@]+"${multiplier_flag[@]}"}
    ${plugin_flag[@]+"${plugin_flag[@]}"}
  )
  printf '%q ' "${command[@]}" > "$result_dir/command.txt"
  printf '\n' >> "$result_dir/command.txt"
  {
    printf 'size=%s\n' "$size_label"
    printf 'workload_profile=%s\n' "$WORKLOAD_PROFILE"
    printf 'total_operations=%s\n' "$total_ops"
    printf 'load_operations=%s\n' "$load_ops"
    printf 'mixed_operations=%s\n' "$mixed_ops"
    printf 'size_ratio=%s\n' "$ratio"
    printf 'arm=%s\n' "$arm"
    printf 'dbbench_seed=%s\n' "$run_seed"
    printf 'repeat=%s\n' "$repeat"
    printf 'experiment_fingerprint=%s\n' "$fingerprint"
    printf 'dbbench_sha256=%s\n' "$DBBENCH_SHA256"
    printf 'rocksdb_portable=%s\n' "$ROCKSDB_PORTABLE_BUILT"
    printf 'build_cxx=%s\n' "$BUILD_CXX_VERSION"
    printf 'dbbench_cpus=%s\n' "${DBBENCH_CPUS:-unpinned}"
    printf 'controller_cpus=%s\n' "${CONTROLLER_CPUS:-unpinned}"
    printf 'cpu_governor=%s\n' "$(cpu_governors)"
    printf 'thp_enabled=%s\n' "$(sed -n 's/.*\[\(.*\)\].*/\1/p' /sys/kernel/mm/transparent_hugepage/enabled 2>/dev/null || echo unavailable)"
    printf 'research_objective_sha256=%s\n' "$RESEARCH_OBJECTIVE_SHA256"
    printf 'diagnostic_run=%s\n' "$DIAGNOSTIC_RUN"
    printf 'prices_status=%s\n' "${PRICES_STATUS:-none}"
    if is_controller_arm "$arm"; then
      printf 'plugin_sha256=%s\n' "$PLUGIN_SHA256"
      printf 'plugin_config_sha256=%s\n' "$plugin_config_sha"
      printf 'controller_objective_mode=%s\n' "$CONTROLLER_OBJECTIVE_MODE"
      printf 'controller_beta_star=%s\n' "${CONTROLLER_BETA_STAR:-headline}"
      # Smoke runs only: these values were not preregistered or measured.
      printf 'plugin_placeholders=%s\n' "${plugin_placeholders#*: }"
    fi
    if is_turn_arm "$arm"; then
      printf 'learner_settings_sha256=%s\n' \
        "$(sha256sum "$TURN_SETTINGS_FILE" | awk '{print $1}')"
      printf 'controller_qbar_standin=%s\n' "${CONTROLLER_QBAR_STANDIN:-none}"
      printf 'learner_seed=%s\n' "$learner_seed"
      printf 'turn_decay=%s\n' "$DECAY"
      printf 'turn_prior=%s\n' "$PRIOR"
      printf 'turn_l0_bill=%s\n' "$L0_BILL"
      printf 'turn_compact_floor=%s\n' "$COMPACT_FLOOR"
    fi
    if [[ "$arm" == hold ]] || is_turn_arm "$arm"; then
      printf 'level_reads=%s\n' "$LEVEL_READS"
      [[ "$arm" != hold || "$LEVEL_READS" != 1 ]] ||
        printf 'level_reads_ops=%s\n' "$LEVEL_READS_OPS"
    fi
    if [[ "$arm" == hold ]]; then
      # The scheduled change the composed config carries (none: empty).
      printf 'hold_apply=%s\n' "$("$PYTHON" -c 'import json, sys; c = json.load(open(sys.argv[1])); print(c["apply_schedule"] if "apply_schedule" in c else "" if "apply_at_op" not in c else "|".join(str(c.get(k, "")) for k in ("apply_at_op", "apply_m", "apply_k0")))' "$result_dir/plugin_config.json")"
      printf 'hold_k0_cap=%s\n' "$HOLD_K0_CAP"
      printf 'hold_start_m=%s\n' "$HOLD_START_M"
    fi
    printf 'level_compaction_dynamic_level_bytes=false\n'
    printf 'use_direct_io=%s\n' "$USE_DIRECT_IO"
    printf 'workload_skew=%s\n' "$WORKLOAD_SKEW"
    printf 'keyrange_num=%s\n' "$([[ "$WORKLOAD_SKEW" == 1 ]] && echo "$KEYRANGE_NUM" || echo 1)"
    # What db_bench was given (dbbench_shared_flags): the key-range fit only
    # for Assoc, the key fit for Assoc and the power law.
    if [[ "$WORKLOAD_SKEW" == 1 ]]; then
      printf 'keyrange_dist=%s,%s,%s,%s\n' "$KEYRANGE_DIST_A" "$KEYRANGE_DIST_B" \
        "$KEYRANGE_DIST_C" "$KEYRANGE_DIST_D"
    else
      printf 'keyrange_dist=0,0,0,0\n'
    fi
    if [[ "$WORKLOAD_SKEW" == 0 ]]; then
      printf 'key_dist=0,0\n'
    else
      printf 'key_dist=%s,%s\n' "$KEY_DIST_A" "$KEY_DIST_B"
    fi
    printf 'value_pareto=%s,%s,%s\n' "$VALUE_THETA" "$VALUE_K" "$VALUE_SIGMA"
    printf 'mix_max_value_size=%s\n' "$MIX_MAX_VALUE_SIZE"
    printf 'iter_pareto=%s,%s,%s\n' "$SCAN_LENGTH" "$ITER_K" "$ITER_SIGMA"
    printf 'level_target_multipliers=%s\n' "${multipliers:-none}"
    printf 'ttl_seconds=%s\n' "${DBBENCH_TTL_SECONDS:-rocksdb_default}"
    printf 'workload_family=%s\n' "$WORKLOAD_FAMILY"
    # D-29: the suite workload and its generator options.
    printf 'suite_workload=%s\n' "${SUITE_WORKLOAD:-none}"
    printf 'mixgraph_decouple_query=%s\n' "$MIXGRAPH_DECOUPLE_QUERY"
    printf 'mixgraph_decouple_sizes=%s\n' "$MIXGRAPH_DECOUPLE_SIZES"
    printf 'mix_insert_ratio=%s\n' "$MIX_INSERT_RATIO"
    printf 'mix_phases=%s\n' "${mix_phases:-none}"
    # D-27 §4: the tree the run started from (none: it loaded its own).
    printf 'tree_dir=%s\n' "${TREE_DIR:-none}"
    printf 'tree_sha256=%s\n' "${TREE_SHA256:-none}"
    printf 'sync_tree_copy=%s\n' "$SYNC_TREE_COPY"
    printf 'isolate_tree_copy=%s\n' "$ISOLATE_TREE_COPY"
    printf 'sys_sampler=%s\n' "$SYS_SAMPLER"
    printf 'preload_keys=%s\n' "${TREE_KEYS:-$load_ops}"
    printf 'preload_seed=%s\n' "${TREE_SEED:-$run_seed}"
    printf 'run_memory_max=%s\n' "${RUN_MEMORY_MAX:-none}"
    printf 'open_files=%s\n' "$OPEN_FILES"
    printf 'session_id=%s\n' "$SESSION_ID"
    printf 'reference_rate=%s\n' "$REFERENCE_RATE"
    printf 'prices_sha256=%s\n' "${PRICES_SHA256:-none}"
    printf 'ssd_trim=%s\n' "$ssd_trim_line"
    printf 'machine_calibration=%s\n' "${MACHINE_CAL_ID:-none}"
    # 04 scores the settled phase on these.
    printf 'settle_hold_seconds=%s\n' "$SETTLE_HOLD_SECONDS"
    printf 'rl_host_log_stride=%s\n' "$RL_HOST_LOG_STRIDE"
    printf 'rl_scan_sample_stride=%s\n' "$scan_stride"
    printf 'rl_cost_sample_stride=%s\n' "$cost_stride"
    printf 'online_prices=%s\n' "$ONLINE_PRICES"
    printf 'instrument_subset=%s\n' "$INSTRUMENT_SUBSET"
    printf 'max_bytes_for_level_base=%s\n' "$MAX_BYTES_FOR_LEVEL_BASE"
    printf 'baseline_level_base_scale=%s\n' "${BASELINE_LEVEL_BASE_SCALE:-1}"
    printf 'num_levels=%s\n' "$NUM_LEVELS"
    printf 'level0_file_num_compaction_trigger=%s\n' "$effective_l0_compaction"
    printf 'level0_slowdown_writes_trigger=%s\n' "$effective_l0_slowdown"
    printf 'level0_stop_writes_trigger=%s\n' "$effective_l0_stop"
    printf 'compaction_priority=%s\n' "$effective_priority"
  } > "$result_dir/metadata.env"
  git rev-parse HEAD > "$result_dir/git_revision.txt" 2>/dev/null || true
  git -C lib/rocksdb rev-parse HEAD > "$result_dir/rocksdb_revision.txt" 2>/dev/null || true
  git status --short > "$result_dir/git_status.txt" 2>/dev/null || true
  git -C lib/rocksdb status --short \
    > "$result_dir/rocksdb_status.txt" 2>/dev/null || true
  git diff --binary > "$result_dir/project_worktree.patch" 2>/dev/null || true
  git -C lib/rocksdb diff --binary \
    > "$result_dir/rocksdb_worktree.patch" 2>/dev/null || true
  {
    printf 'uname=%s\n' "$(uname -a)"
    printf 'hostname=%s\n' "$(hostname)"
    printf 'db_bench=%s\n' "$DB_BENCH"
    printf 'python=%s\n' "$PYTHON"
    printf 'db_root=%s\n' "$DB_ROOT"
    printf 'results_root=%s\n' "$RESULTS_ROOT"
  } > "$result_dir/environment.env"

  echo "[run] $size_label T=$ratio $arm"
  local start_ns end_ns status
  start_sys_sampler "$result_dir" "$db_dir"
  start_ns="$(date +%s%N)"
  set +e
  env RL_PRESSURE_EPISODE_LOG="$result_dir/pressure_episodes.jsonl" \
    "${command[@]}" > "$result_dir/run.log" 2>&1
  status=$?
  set -e
  end_ns="$(date +%s%N)"
  stop_sys_sampler
  if is_turn_arm "$arm"; then
    stop_trainer "$result_dir" || {
      touch "$result_dir/FAILED_TRAINER"
      echo "The trainer failed; keeping the result and DB: $result_dir" >&2
      exit 5
    }
  fi
  # D-13 §6: an arm whose tree did not settle is invalid and reported, and
  # the matrix goes on. db_bench has already stopped it after the load.
  # Only the tree's own state counts: a WaitForCompact error or a failed
  # property read is a failed run, left to check_log.
  if grep -qE '^RL_SETTLED ok=0 .* reason=(compaction pending|L0 files)' \
      "$result_dir/run.log"; then
    echo "[unsettled] $size_label T=$ratio $arm:" \
         "$(grep '^RL_SETTLED' "$result_dir/run.log")" >&2
    cp "$db_dir/LOG" "$result_dir/rocksdb_LOG.txt" 2>/dev/null || true
    keep_run_manifest "$db_dir" "$result_dir"
    touch "$result_dir/UNSETTLED"
    printf '%s\t%s\t%s\t%s\tunsettled\t%s\n' \
      "$size_label" "$ratio" "$repeat" "$arm" "$result_dir" >> "$INDEX"
    if [[ "$KEEP_DATABASES" == "1" ]]; then
      evict_kept_db "$db_dir"
    else
      rm -rf "$db_dir"
    fi
    evict_run_logs "$result_dir"
    return
  fi
  check_log "$status" "$result_dir/run.log" || exit 4
  # A controller arm whose plugin fell back, took a masked action or lost a
  # log line ran something other than its config; it is kept, not scored.
  if is_controller_arm "$arm"; then
    local plugin_mode=hold-only
    ! is_turn_arm "$arm" || plugin_mode=turn
    "$PYTHON" "$LIB/check_plugin_run.py" \
      --stdout "$result_dir/run.log" \
      --decisions "$result_dir/decisions.jsonl" \
      --transitions "$result_dir/transitions.jsonl" --mode "$plugin_mode" \
      --config "$result_dir/plugin_config.json" \
      --host-log "$result_dir/host_log.jsonl" \
      --output "$result_dir/plugin_check.json" || {
        touch "$result_dir/FAILED_PLUGIN_CHECK"
        echo "The plugin check failed; keeping the result and DB: $result_dir" >&2
        exit 8
      }
  fi
  printf 'elapsed_seconds=%.6f\n' "$(( end_ns - start_ns ))e-9" \
    >> "$result_dir/metadata.env"
  cp "$db_dir/LOG" "$result_dir/rocksdb_LOG.txt" 2>/dev/null || true
  keep_run_manifest "$db_dir" "$result_dir"
  # The prices the run is recorded under (OBJ-2); 04 prices it with these.
  [[ -z "$PRICES_SHA256" ]] || cp "$PRICES_FILE" "$result_dir/prices.json"
  "$PYTHON" "$LIB/compaction_measurements.py" \
    "$result_dir/host_log.jsonl" --num-levels "$NUM_LEVELS" \
    --output "$result_dir/compaction_measurements.json" || {
      echo "Incomplete compaction measurements; keeping database and logs: $result_dir" >&2
      exit 6
    }
  local before after
  before="$(sst_bytes "$db_dir")"

  # This process is outside the measured phase. It supplies the physical size
  # of the same data after garbage removal; its I/O is not included in WAF.
  set +e
  ${MEMORY_SCOPE[@]+"${MEMORY_SCOPE[@]}"} \
    ${DBBENCH_LAUNCHER[@]+"${DBBENCH_LAUNCHER[@]}"} \
    "$DB_BENCH" --benchmarks=compact --num="$keys" \
    --max_bytes_for_level_multiplier="$ratio" --compaction_style=0 \
    --level0_file_num_compaction_trigger="$effective_l0_compaction" \
    --level0_slowdown_writes_trigger="$effective_l0_slowdown" \
    --level0_stop_writes_trigger="$effective_l0_stop" \
    --compaction_pri="$effective_priority" \
    --use_existing_db=1 --db="$db_dir" "${COMMON[@]}" \
    ${multiplier_flag[@]+"${multiplier_flag[@]}"} \
    > "$result_dir/compact.log" 2>&1
  status=$?
  set -e
  check_log "$status" "$result_dir/compact.log" || exit 4
  after="$(sst_bytes "$db_dir")"
  cp "$db_dir/LOG" "$result_dir/rocksdb_LOG_after_compact.txt" 2>/dev/null || true
  {
    printf 'sst_bytes_before_full_compaction=%s\n' "$before"
    printf 'sst_bytes_after_full_compaction=%s\n' "$after"
  } > "$result_dir/sizes.env"

  touch "$result_dir/COMPLETED"
  printf '%s\t%s\t%s\t%s\tcompleted\t%s\n' \
    "$size_label" "$ratio" "$repeat" "$arm" "$result_dir" >> "$INDEX"
  if [[ "$KEEP_DATABASES" != "1" ]]; then
    rm -rf "$db_dir"
  else
    evict_kept_db "$db_dir"
  fi
  evict_run_logs "$result_dir"
}

echo "[matrix] sizes=$WORKLOAD_SIZES_M T=$SIZE_RATIOS arms=$EXPERIMENT_ARMS repeats=$REPEATS"
echo "[output] $RESULTS_ROOT"
echo "[db]     $DB_ROOT"
pair_index=0
read -r -a arm_list <<< "$EXPERIMENT_ARMS"
for repeat in $(seq 1 "$REPEATS"); do
  for size_m in $WORKLOAD_SIZES_M; do
    for ratio in $SIZE_RATIOS; do
      if [[ "$ALTERNATE_ARM_ORDER" == "1" ]] && (( pair_index % 2 == 1 )); then
        for (( index=${#arm_list[@]}-1; index>=0; --index )); do
          run_arm "$size_m" "$ratio" "${arm_list[index]}" "$repeat"
        done
      else
        for arm in "${arm_list[@]}"; do
          run_arm "$size_m" "$ratio" "$arm" "$repeat"
        done
      fi
      pair_index=$(( pair_index + 1 ))
    done
  done
done

echo
echo "Experiments complete: $RESULTS_ROOT"
echo "Generate graphs with:"
echo "  $PYTHON scripts/dbbench_pipeline/lib/summarize_runs.py --results '$RESULTS_ROOT'"
