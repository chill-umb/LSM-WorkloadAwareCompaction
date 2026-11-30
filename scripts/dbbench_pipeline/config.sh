#!/usr/bin/env bash
# One configuration file for the complete db_bench experiment pipeline.
# All sizes are bytes unless the variable name says otherwise.

# A suite workload (SUITE_WORKLOAD, below) sets these itself. Any of them
# given from the environment beside it would be overridden, so 03 refuses
# them; this records which were given, before the defaults below fill them.
SUITE_OWNED_VARIABLES="WORKLOAD_PROFILE WORKLOAD_SKEW MIX_GET_RATIO MIX_PUT_RATIO MIX_SEEK_RATIO MIX_INSERT_RATIO MIX_PHASE_MIXES MIXGRAPH_DECOUPLE_QUERY MIXGRAPH_DECOUPLE_SIZES"
SUITE_ENVIRONMENT_SET=""
for _suite_variable in $SUITE_OWNED_VARIABLES; do
  [[ -z "${!_suite_variable+x}" ]] ||
    SUITE_ENVIRONMENT_SET+="${SUITE_ENVIRONMENT_SET:+ }$_suite_variable"
done
unset _suite_variable

# Workload matrix.
WORKLOAD_PROFILE="${WORKLOAD_PROFILE:-assoc-v1}"
WORKLOAD_SIZES_M="${WORKLOAD_SIZES_M:-10 20 30 40 50}"
SIZE_RATIOS="${SIZE_RATIOS:-2 6 10}"
EXPERIMENT_ARMS="${EXPERIMENT_ARMS:-regular rl}"
REPEATS="${REPEATS:-1}"
# calibration: oracle + provisional manifest + compact latency log
# holdout: oracle + calibrated manifest + non-mutating safety-shadow log
# experiment: ordinary paired/smoke runs with mandatory learner-health gating
RL_RUN_PHASE="${RL_RUN_PHASE:-experiment}"

# Pathway B1 --- after Cao et al., "Characterizing, Modeling, and Benchmarking
# RocksDB Key-Value Workloads at Facebook", FAST 2020. The operation mix
# (MIX_*_RATIO) is their UDB `Assoc` mix. The key-distribution (KEYRANGE_DIST_*,
# KEY_DIST_*), value-size (VALUE_*) and scan-length (ITER_*) parameters are not
# an `Assoc` fit: they are the fit they publish for ZippyDB (§7.3, Appendix
# A.3), the only numeric mixgraph fit in the paper (PREREGISTRATION D-24 §1
# item 13). These are db_bench's own flag defaults for that fit; the paper's
# appendix, the RocksDB wiki and its section 7.4 disagree at the second decimal
# and this picks the tool's values rather than silently choosing among them.
#
# 29% initial unique inserts, then 71% mixed operations. The load phase runs
# under native compaction and outside the measured window (rlsuspend +
# resetstats), so LOAD_PERCENT shapes the starting tree, not the measurement.
LOAD_PERCENT="${LOAD_PERCENT:-29}"
MIX_GET_RATIO="${MIX_GET_RATIO:-0.806}"
MIX_PUT_RATIO="${MIX_PUT_RATIO:-0.159}"
MIX_SEEK_RATIO="${MIX_SEEK_RATIO:-0.035}"
# Scan length is the generalized Pareto of ParetoCdfInversion, so SCAN_LENGTH is
# its `theta` --- the floor, not the typical length. At the fit below the median
# is ~27 entries and ~5% of draws exceed MIX_MAX_SCAN_LENGTH, which db_bench
# applies as a modulo rather than a clamp (db_bench_tool.cc:7357). Identical for
# every arm, so it cannot bias a paired difference.
SCAN_LENGTH="${SCAN_LENGTH:-0}"
ITER_K="${ITER_K:-2.517}"
ITER_SIGMA="${ITER_SIGMA:-14.236}"
MIX_MAX_SCAN_LENGTH="${MIX_MAX_SCAN_LENGTH:-10000}"

# Key skew. mixgraph only builds hot key ranges when at least one
# KEYRANGE_DIST_* is nonzero; all-zero yields uniform random keys, which is the
# pre-2026-09-20 `balanced-v1` family and is what made the workload
# near-garbage-free. Set WORKLOAD_SKEW=0 to restore it for the uniform control
# arms that criterion B-1 compares against.
# WORKLOAD_SKEW=2 is D-13's second Gate N2 workload, "YCSB-B operation mix
# with power-law key popularity" (never Zipfian or YCSB-B): keyrange_num 1 and
# no keyrange_dist, so mixgraph draws keys from f(x) = a x^b at KEY_DIST_A/B,
# the key-hotness power law of the ZippyDB fit above (Cao et al. Appendix A.3),
# not an `Assoc` fit. It needs MIX_GET_RATIO=0.95 MIX_PUT_RATIO=0.05
# MIX_SEEK_RATIO=0, which 03 checks against the contract.
WORKLOAD_SKEW="${WORKLOAD_SKEW:-1}"
KEYRANGE_NUM="${KEYRANGE_NUM:-30}"          # skew-intensity axis; sweep {5, 30, 100}
KEYRANGE_DIST_A="${KEYRANGE_DIST_A:-14.18}"
KEYRANGE_DIST_B="${KEYRANGE_DIST_B:--2.917}"
KEYRANGE_DIST_C="${KEYRANGE_DIST_C:-0.0164}"
KEYRANGE_DIST_D="${KEYRANGE_DIST_D:--0.08082}"
KEY_DIST_A="${KEY_DIST_A:-0.002312}"
KEY_DIST_B="${KEY_DIST_B:-0.3467}"

# Value size for the mixed phase, also a generalized Pareto. VALUE_THETA is the
# floor and the distribution adds sigma/(1-k) = 34.5 bytes on top, so 925.5
# gives a measured mean of 960.4 --- the project's record size, kept so the
# level ladder, the populated depth and the T sweep stay comparable with the
# geometry every other constant is calibrated for. The ZippyDB fit's own theta
# is 0 (mean ~34 bytes); departing from it is deliberate and must be reported
# as "the `Assoc` operation mix on Cao et al.'s ZippyDB parameter fit, at the
# project's record size" (D-1's label as D-24 §1 item 13 corrects it), never
# as the published value distribution.
#
# MIX_MAX_VALUE_SIZE is NOT cosmetic: db_bench applies it as `val_size %
# value_max` (db_bench_tool.cc:7316), so the 1024 default wraps the 6.85% of
# draws above it down to as little as 1 byte and pulls the mean to 890.2.
VALUE_THETA="${VALUE_THETA:-925.5}"
VALUE_K="${VALUE_K:-0.2615}"
VALUE_SIGMA="${VALUE_SIGMA:-25.45}"
MIX_MAX_VALUE_SIZE="${MIX_MAX_VALUE_SIZE:-65536}"

# The Programme 1 workload suite (PREREGISTRATION D-29). SUITE_WORKLOAD is one
# of W1-W5 (D-29 §2); 03 then calls apply_suite_workload, which sets the
# profile, family, keys, mix and decoupling from suite_workload_recipe. Empty:
# the runs before D-29, set by the variables above.
SUITE_WORKLOAD="${SUITE_WORKLOAD:-}"
# db_bench's suite options (fork 5eff2f075; D-29 §1). 0 and empty are the
# released behaviour, and add no flag, so stock db_bench (ACT-4) still runs.
#   MIXGRAPH_DECOUPLE_QUERY  the query type from its own random stream
#   MIXGRAPH_DECOUPLE_SIZES  value size and scan length from their own stream
#   MIX_INSERT_RATIO         inserts of new keys (W4): uniform keys, 1 thread
#   MIX_PHASE_MIXES          phases (W5): "get:put:seek[:insert]" per phase,
#                            joined by ";". The run's operations are split
#                            equally, the remainder going to the last phase;
#                            the MIX_*_RATIO values are then 0.
MIXGRAPH_DECOUPLE_QUERY="${MIXGRAPH_DECOUPLE_QUERY:-0}"
MIXGRAPH_DECOUPLE_SIZES="${MIXGRAPH_DECOUPLE_SIZES:-0}"
MIX_INSERT_RATIO="${MIX_INSERT_RATIO:-0}"
MIX_PHASE_MIXES="${MIX_PHASE_MIXES:-}"
# D-29 §1 and §3: the suite's run shape, geometry and grid. 31 and 33 pass
# them to every preload and run; for a long suite run (more than
# PREFLIGHT_SHORT_RUN_MAX_M million operations, or preloaded keys) 03 and 31
# refuse any other value. The memory cap applies as systemd-run's MemoryMax.
SUITE_PRELOAD_KEYS="${SUITE_PRELOAD_KEYS:-20000000}"
SUITE_RUN_OPERATIONS_M="${SUITE_RUN_OPERATIONS_M:-40}"
SUITE_WRITE_BUFFER_SIZE="${SUITE_WRITE_BUFFER_SIZE:-16777216}"   # 16 MiB
SUITE_TARGET_FILE_SIZE="${SUITE_TARGET_FILE_SIZE:-4194304}"      # 4 MiB
SUITE_BLOCK_CACHE_SIZE="${SUITE_BLOCK_CACHE_SIZE:-8388608}"      # 8 MiB
SUITE_OPEN_FILES="${SUITE_OPEN_FILES:--1}"
SUITE_MEMORY_MAX="${SUITE_MEMORY_MAX:-32G}"
# (L1 base in MiB : L0 trigger) pairs, and T. D-29 §3: 81 settings.
SUITE_SETTINGS="${SUITE_SETTINGS:-64:2 64:4 128:2 128:4 128:8 256:2 256:4 256:8 256:16}"
SUITE_T="${SUITE_T:-2 3 4 5 6 7 8 9 10}"
# The owner's plan of 2026-10-16: W1 and W2 run now; W3-W5 are built and
# tested, and run when SUITE_WORKLOADS names them.
SUITE_WORKLOADS="${SUITE_WORKLOADS:-W1 W2}"
# Every setting's preload uses this one seed (D-27 §1). It lies outside the
# run seeds DBBENCH_SEED + repeat - 1, so no run replays its tree's load draws.
PRELOAD_SEED="${PRELOAD_SEED:-1000}"
# Where 31 archives the trees (ignored by git, as DB_ROOT; 33 uses
# $NVME/suite-trees), and the tree a run of 03 starts from (empty:
# 03 loads in the run's own process, as before D-27). RUN_MEMORY_MAX is the
# cap a preload or a run on a tree runs under (empty: none; long suite runs
# need SUITE_MEMORY_MAX).
TREE_ROOT="${TREE_ROOT:-.dbbench_pipeline_trees}"
TREE_DIR="${TREE_DIR:-}"
RUN_MEMORY_MAX="${RUN_MEMORY_MAX:-}"

# D-29 §2: "<profile> <family> <WORKLOAD_SKEW> <get> <put> <seek> <insert>
# <phase mixes or ->". The family names the contract's workloads entry and
# q-bar; W3-W5's await the contract edit of D-29 §6.
suite_workload_recipe() {  # $1=W1..W5
  case "$1" in
    W1) echo "w1-assoc assoc 1 0.806 0.159 0.035 0 -" ;;
    W2) echo "w2-read-heavy powerlaw_get95 2 0.95 0.05 0 0 -" ;;
    W3) echo "w3-update-heavy powerlaw_put90 2 0.1 0.9 0 0 -" ;;
    W4) echo "w4-growth growth_insert90 0 0.1 0 0 0.9 -" ;;
    W5) echo "w5-phased phased_uniform 0 0 0 0 0 0.1:0.9:0;0.5:0.5:0;0.9:0.1:0" ;;
    *) return 1 ;;
  esac
}

# Sets the suite workload's variables (and SUITE_FAMILY); nothing without
# SUITE_WORKLOAD. Every suite workload runs both decouplings (D-29 §1).
apply_suite_workload() {
  local recipe
  SUITE_FAMILY=""
  [[ -n "$SUITE_WORKLOAD" ]] || return 0
  recipe="$(suite_workload_recipe "$SUITE_WORKLOAD")" || {
    echo "SUITE_WORKLOAD must be one of W1-W5 (PREREGISTRATION D-29 §2);" \
         "got: $SUITE_WORKLOAD" >&2
    return 1
  }
  [[ -z "$SUITE_ENVIRONMENT_SET" ]] || {
    echo "SUITE_WORKLOAD=$SUITE_WORKLOAD sets $SUITE_ENVIRONMENT_SET itself;" \
         "unset them." >&2
    return 1
  }
  read -r WORKLOAD_PROFILE SUITE_FAMILY WORKLOAD_SKEW MIX_GET_RATIO \
    MIX_PUT_RATIO MIX_SEEK_RATIO MIX_INSERT_RATIO MIX_PHASE_MIXES <<< "$recipe"
  [[ "$MIX_PHASE_MIXES" != - ]] || MIX_PHASE_MIXES=""
  MIXGRAPH_DECOUPLE_QUERY=1
  MIXGRAPH_DECOUPLE_SIZES=1
}

# W5's --mix_phases for a run of $1 operations: MIX_PHASE_MIXES' phases with
# equal shares, the remainder in the last (40M: 13,333,333 twice, then
# 13,333,334, as D-29 §2 gives them). Empty without phases.
mix_phases_for() {  # $1=operations
  local -a mixes
  local count share index out=""
  [[ -n "$MIX_PHASE_MIXES" ]] || return 0
  IFS=';' read -r -a mixes <<< "$MIX_PHASE_MIXES"
  count="${#mixes[@]}"
  share=$(( $1 / count ))
  for (( index = 0; index < count; index++ )); do
    if (( index == count - 1 )); then
      out+="$(( $1 - share * (count - 1) )):${mixes[index]}"
    else
      out+="$share:${mixes[index]};"
    fi
  done
  printf '%s' "$out"
}

# Record and LSM geometry, matching the parameters historically used by
# run_vanilla_sweep.sh.
KEY_SIZE="${KEY_SIZE:-64}"
VALUE_SIZE="${VALUE_SIZE:-960}"
WRITE_BUFFER_SIZE="${WRITE_BUFFER_SIZE:-2097152}"        # 2 MiB
TARGET_FILE_SIZE="${TARGET_FILE_SIZE:-524288}"           # 512 KiB
MAX_BYTES_FOR_LEVEL_BASE="${MAX_BYTES_FOR_LEVEL_BASE:-16777216}"  # 16 MiB
# T=2 needs additional depth at the 50M scale; all arms use the same maximum
# so changing T does not silently change the available tree depth.
NUM_LEVELS="${NUM_LEVELS:-13}"
MAX_BACKGROUND_JOBS="${MAX_BACKGROUND_JOBS:-2}"
BLOCK_CACHE_SIZE="${BLOCK_CACHE_SIZE:-8388608}"          # 8 MiB
BLOCK_SIZE="${BLOCK_SIZE:-4096}"                         # 4 KiB data blocks
BLOOM_BITS="${BLOOM_BITS:-10}"
DISABLE_WAL="${DISABLE_WAL:-1}"
# Direct I/O for both the read path and background flush/compaction. Pinned OFF
# on measured evidence from the measurement node, 10M T=2: mixgraph ran at
# 2,750 ops/s with direct I/O (max_open_files=-1; 1,960 at 1000) against
# 58,332 ops/s buffered, a 21x penalty putting the Gate 1 sweep near 95 h.
# Buffered means the host page cache holds the ~3.7 GB database, so latency,
# runtime and stall figures are warm-cache and must be reported as such. Write,
# point-read and space amplification, per-level merge survival and the
# capacity-space curve are byte ratios set by tree shape, so they are
# unaffected. May be toggled to 1 for the final paper benchmark if the
# amplification results justify the cost; such runs carry fingerprint dio1 and
# cannot be pooled with dio0 runs. compaction_readahead_size stays at the
# pinned tree's 2 MB default either way.
USE_DIRECT_IO="${USE_DIRECT_IO:-0}"
# Per-level target multipliers (PATHWAYS Pathway A), passed to db_bench's
# --level_target_multipliers: ":"-separated, one entry per level, entry 0 = 1,
# each in [0.5, 2.0], never shrinking a level's target below the one above it.
# RocksDB rejects anything else at open. Empty means all 1. Example at
# num_levels=7, holding L5 at 2x:
#   LEVEL_TARGET_MULTIPLIERS="1:1:1:1:1:2:1"
LEVEL_TARGET_MULTIPLIERS="${LEVEL_TARGET_MULTIPLIERS:-}"
L0_COMPACTION_TRIGGER="${L0_COMPACTION_TRIGGER:-4}"
L0_SLOWDOWN_TRIGGER="${L0_SLOWDOWN_TRIGGER:-20}"
L0_STOP_TRIGGER="${L0_STOP_TRIGGER:-36}"
COMPACTION_PRIORITY="${COMPACTION_PRIORITY:-3}"  # RocksDB kMinOverlappingRatio
SOFT_PENDING_BYTES="${SOFT_PENDING_BYTES:-68719476736}"  # 64 GiB
HARD_PENDING_BYTES="${HARD_PENDING_BYTES:-137438953472}" # 128 GiB
OPEN_FILES="${OPEN_FILES:-1000}"
# RocksDB's options.ttl (db_bench --ttl_seconds), off by default (owner, 2026-11-22). RocksDB's own default, 30 days,
# keys two leveled rules to a file's oldest ancestor time, which a preloaded tree's files carry from its load: past
# ttl/2 a merge's output is cut around old files of the level it writes (FillFilesToCutForTtl) and old files are
# boosted in the pick (FileTtlBooster). The 11-04 trees crossed 15 days on 2026-11-19 ~20:02 UTC and every run after
# merged differently with nothing else changed (~/node_ops/diag/2026-11-22-ck4/NOTES.md). While a tree's files are
# younger than ttl/2 both rules do nothing, so 0 reproduces the runs made before then. An integer (seconds), or
# empty: no flag, RocksDB's default (every run before 2026-11-22). The fingerprint carries ttl<N> when set.
DBBENCH_TTL_SECONDS="${DBBENCH_TTL_SECONDS-0}"

# Reproducibility and execution.
DBBENCH_SEED="${DBBENCH_SEED:-1}"
THREADS="${THREADS:-1}"
STATS_DUMP_PERIOD_SECONDS="${STATS_DUMP_PERIOD_SECONDS:-20}"
# Target microarchitecture for the measured RocksDB/db_bench build, passed to
# RocksDB's PORTABLE cache variable. RocksDB turns 0 into -march=native, which
# silently resolves to a generic or older microarchitecture when the compiler
# does not recognise the host CPU; naming the target turns that into a
# configure-time failure instead. The measurement nodes are Chameleon
# CHI@NCAR Zen 5, so znver5 is the default. Needs GCC 14.1+ or Clang 19+.
ROCKSDB_PORTABLE="${ROCKSDB_PORTABLE:-znver5}"
# CPU pinning for the measured processes, as taskset -c lists. db_bench and the
# Python controller must not share a last-level cache: a controller sharing L3
# with db_bench evicts its cache lines even from a core of its own. The
# measurement node is a single-socket, single-NUMA-node AMD EPYC 4545P with SMT
# off, 16 cores in two 8-core CCDs, so CPU N is physical core N and cores 0-7
# and 8-15 are separate L3 domains. Both sets apply to every arm, including
# `regular`, which starts no controller: an arm that had the controller's cores
# to itself would not be comparable with one that did not. Empty disables
# pinning. 03_run_experiments.sh validates the sets and records them per arm.
DBBENCH_CPUS="${DBBENCH_CPUS-0-7}"
CONTROLLER_CPUS="${CONTROLLER_CPUS-8}"
DBBENCH_BUILD_DIR="${DBBENCH_BUILD_DIR:-build-dbbench}"
PYTHON_VENV="${PYTHON_VENV:-.venv-dbbench}"
BUILD_JOBS="${BUILD_JOBS:-$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 1)}"

# Tests and the preflight (CLAUDE.md "Tests", plan §6). 01b builds the fork's
# own gtest files, listed here relative to lib/rocksdb, in a separate Debug
# tree so RocksDB's asserts fire; upstream test files are never listed. A
# listed file that does not exist yet is skipped.
FORK_TEST_SOURCES="${FORK_TEST_SOURCES:-db/level_target_multipliers_test.cc db/per_level_read_counters_test.cc db/rl_controller_host_test.cc tools/mixgraph_suite_test.cc db/rl_zero_overlap_test.cc}"
DBBENCH_TEST_BUILD_DIR="${DBBENCH_TEST_BUILD_DIR:-build-dbbench-debug}"
# The controller plugin (controller/, plan §3): its Release library, built by
# 13's step 1, and the Debug tree 01b builds its unit tests in.
CONTROLLER_BUILD_DIR="${CONTROLLER_BUILD_DIR:-build-controller}"
CONTROLLER_PLUGIN="${CONTROLLER_PLUGIN:-$CONTROLLER_BUILD_DIR/librl_controller.so}"
CONTROLLER_TEST_BUILD_DIR="${CONTROLLER_TEST_BUILD_DIR:-build-controller-debug}"
# Controller arms (03's hold and rules; plugin_config.py composes each arm's
# config). The objective mode sets beta at the contract's headline beta*.
# The bounds are D-18's file and b_max with the Gate N3 rules are their
# preregistration's; while either is missing or holds a null, 03 refuses the
# arm. PLUGIN_PLACEHOLDERS=1 fills the gaps with smoke values, and only runs
# of at most PREFLIGHT_SHORT_RUN_MAX_M million operations accept it.
CONTROLLER_OBJECTIVE_MODE="${CONTROLLER_OBJECTIVE_MODE:-read}"
# The priority modes' beta* (empty: the contract's headline). Another of the
# contract's reported beta* only in a DIAGNOSTIC_RUN=1 matrix (plugin_config).
CONTROLLER_BETA_STAR="${CONTROLLER_BETA_STAR:-}"
ACTION_BOUNDS_FILE="${ACTION_BOUNDS_FILE:-config/action_bounds.json}"
CONTROLLER_RULES_FILE="${CONTROLLER_RULES_FILE:-config/controller_rules.json}"
PLUGIN_PLACEHOLDERS="${PLUGIN_PLACEHOLDERS:-0}"
# The learner arms (03's prior and learned; plan step 10, PREREGISTRATION
# D-24 §2's exploratory track, balanced mode: CONTROLLER_OBJECTIVE_MODE=
# balanced). LEARNER_SETTINGS_FILE holds the plugin's explore, push interval
# and weights_required ("plugin", or "evaluation" when frozen) and the
# trainer's settings ("learner"). A learned arm starts the trainer
# (rl_agent/learner/trainer.py) on CONTROLLER_CPUS. LEARNER_CHAIN=1 hands
# each learned arm's checkpoint to the next one in the same 03 call, the
# first starting from LEARNER_CHECKPOINT_IN (empty: a cold start).
# LEARNER_FROZEN=1 runs no trainer: the plugin reads LEARNER_WEIGHTS_FILE,
# copied into the arm, with the evaluation settings.
LEARNER_SETTINGS_FILE="${LEARNER_SETTINGS_FILE:-config/learner_settings.json}"
# learned2's settings (controller/learned2.h; owner, 2026-11-05): the plugin's
# keys under "plugin", trainer2's under "learner2".
LEARNER2_SETTINGS_FILE="${LEARNER2_SETTINGS_FILE:-config/learner2_settings.json}"
# The turn arms' settings (controller/turn.h): the plugin's keys under
# "plugin" (turn_arch comes from the arm: turn factored, turn_vdn vdn), the
# turn trainer's under "trainer".
TURN_SETTINGS_FILE="${TURN_SETTINGS_FILE:-config/turn_settings.json}"
# The turn arms' decay feature flag, the plugin config's
# turn_decay: 1 every level's setting drifts back toward its start
# (controller/turn.cc DecayAnchors, turn_kappa); 0 a level stays where the
# agent set it (hold keeps it). 0 breaks ACT-5, so a diagnostic run only.
DECAY="${DECAY:-1}"
# The turn arms' L0 prior feature flag, the plugin config's turn_prior
# (owner, 2026-11-09): 1 L0's choice is the net's score minus the October L0
# formula's change of one turn's cost over the forecast window
# (controller/prior.h L0TurnPrior), the trainer learning the net as that
# correction; 0 the net's scores alone. 1 is not preregistered: a diagnostic
# run only.
PRIOR="${PRIOR:-0}"
# The turn arms' L0 bill feature flag, the plugin config's turn_l0_bill
# (owner, 2026-11-09): 1 each turn line also logs L0's read counts over the
# turn, and the trainer's reward is L0's own bill (those reads at cost model
# 2's prices plus the L0 merges that finished in the turn, each charged
# whole) with no shaping; L0 alone (the turn settings' turn_acting 1) and
# merge_charge not "rate". 0 the whole turn's J, as before. 1 is not
# preregistered: a diagnostic run only.
L0_BILL="${L0_BILL:-0}"
# The turn arms' compact floor feature flag, the plugin config's
# turn_compact_floor (owner, 2026-11-09): 1 L0's mask blocks compact while
# L0's anchor is at the lowest K rung (compact there sends K = max(1, n0),
# below the ladder, with no rung change); 0 the mask as before. 1 is not
# preregistered: a diagnostic run only.
COMPACT_FLOOR="${COMPACT_FLOOR:-0}"
# The per-level read log's flag, the plugin config's level_reads (owner,
# 2026-11-10): 1 the turn arms' every turn line carries "level_reads", every
# level's read counts over the turn, and the hold arm writes a "level_reads"
# line per LEVEL_READS_OPS operations (and a last one at the drain), so the
# per-level bills can be built and judged offline; 0 neither. Logging only:
# no decision, action, reward or price reads it, it is not diagnostic only,
# and it stays out of the fingerprint (03's plugin_config_sha256 drops it).
LEVEL_READS="${LEVEL_READS:-0}"
# The hold arm's window under LEVEL_READS=1: the turn length
# (config/turn_settings.json turn_ops), so its lines line up with turns.
LEVEL_READS_OPS="${LEVEL_READS_OPS:-64000}"
# A diagnostic run may price with a stated q-bar while the contract's is open
# (D-29 §6); empty: none, and a learner arm is refused.
CONTROLLER_QBAR_STANDIN="${CONTROLLER_QBAR_STANDIN:-}"
LEARNER_CHAIN="${LEARNER_CHAIN:-1}"
LEARNER_CHECKPOINT_IN="${LEARNER_CHECKPOINT_IN:-}"
LEARNER_FROZEN="${LEARNER_FROZEN:-0}"
LEARNER_WEIGHTS_FILE="${LEARNER_WEIGHTS_FILE:-}"
# The hold arm's scheduled change (owner, 2026-10-07; the step-response test
# of the settling condition C3; diagnostic runs only, plugin_config.py
# refuses it otherwise): at the first poll at or after operation
# HOLD_APPLY_AT_OP the plugin applies HOLD_APPLY_M (":"-separated, one value
# per level, L0's 1) and HOLD_APPLY_K0 (empty: keep the L0 trigger), once.
# Empty HOLD_APPLY_AT_OP: no change (ARCH-5's hold arm).
HOLD_APPLY_AT_OP="${HOLD_APPLY_AT_OP:-}"
HOLD_APPLY_M="${HOLD_APPLY_M:-}"
HOLD_APPLY_K0="${HOLD_APPLY_K0:-}"
# Several scheduled changes in place of the one above (owner, 2026-10-21; the
# K-step batch's multi-change runs; diagnostic runs only): ";"-separated
# "op|m|k0" entries, rising ops, k0 0 keeps the trigger. HOLD_K0_CAP: the
# hold arm's k0_cap in place of D-18's, the bound its scheduled triggers are
# checked against (hold-only never acts; below the slowdown trigger).
HOLD_APPLY_SCHEDULE="${HOLD_APPLY_SCHEDULE:-}"
HOLD_K0_CAP="${HOLD_K0_CAP:-}"
# The hold arm's start multipliers (owner, 2026-10-08; the reverse step test:
# load under a profile, change it at n_w with HOLD_APPLY_*; diagnostic runs
# only, 03 refuses it otherwise): ":"-separated, one value per level, L0's 1,
# given to db_bench from the open as a static profile is (so the fingerprint
# carries it as its ltm segment). Empty: the hold arm starts at m = 1
# (ARCH-5's hold arm).
HOLD_START_M="${HOLD_START_M:-}"
# Seconds a trainer may take to finish after db_bench exits.
LEARNER_STOP_TIMEOUT_SECONDS="${LEARNER_STOP_TIMEOUT_SECONDS:-600}"
# Written by 13, checked by 03 before any run larger than
# PREFLIGHT_SHORT_RUN_MAX_M million operations (the preflight's own runs are
# 1M and 2M).
PREFLIGHT_MARKER="${PREFLIGHT_MARKER:-$DBBENCH_BUILD_DIR/PREFLIGHT_PASSED}"
PREFLIGHT_SHORT_RUN_MAX_M="${PREFLIGHT_SHORT_RUN_MAX_M:-2}"
# Reports and run outputs of the preflight's steps 3 and 4.
PREFLIGHT_WORK_DIR="${PREFLIGHT_WORK_DIR:-$DBBENCH_BUILD_DIR/preflight}"
# ACT-4 (PATHWAYS Pathway A §6): "stock" is upstream RocksDB 11.1.1, the
# fork's upstream base, with none of the fork's changes, built by 01c with 01
# and 02's flags. The patched db_bench at m = 1 must match it.
STOCK_ROCKSDB_COMMIT="${STOCK_ROCKSDB_COMMIT:-6cdeb9d9d0630763327f512e6255cab33f6834e7}"
STOCK_SOURCE_DIR="${STOCK_SOURCE_DIR:-build-dbbench-stock-src}"
STOCK_BUILD_DIR="${STOCK_BUILD_DIR:-build-dbbench-stock}"
# Pairs of the ACT-4 runs (1M operations, T=2 each). Five is the parity gate's floor for a
# paired envelope; the evaluator reports "undecided" if the data need more.
PARITY_PAIRS="${PARITY_PAIRS:-5}"
# D-13's stall margin, reused as ACT-4's stall allowance: the patched binary's
# stall fraction may exceed stock's by at most this, as a paired bound.
PARITY_STALL_FRACTION_MARGIN="${PARITY_STALL_FRACTION_MARGIN:-0.02}"

# Programme 1 measured phase (PREREGISTRATION D-13 §6): after the load, the
# settle step waits for compaction and then holds h_w seconds with nothing
# due; every mixgraph operation is then scored, on native and static arms.
SETTLE_HOLD_SECONDS="${SETTLE_HOLD_SECONDS:-10}"
# Host log counter snapshots (PREREGISTRATION D-23 §3(a), D-24 §2; the interim
# binary's "snap" records): one every RL_HOST_LOG_STRIDE operations, n_str
# (owner, 2026-10-04: 100 on the exploratory track). 0 writes none, and is
# what a binary before the interim instruments needs.
RL_HOST_LOG_STRIDE="${RL_HOST_LOG_STRIDE:-100}"
# Sampled scans (host log schema 4, 2026-11-29; db_bench --rl_scan_sample_stride): one in RL_SCAN_SAMPLE_STRIDE
# forward user seeks written to the host log's "scans" records, the live read model's scan input. 03 passes it to
# controller arms only: natives run without it, since the sampling is a fork addition and its
# cost belongs to the controller. 0 samples none. The fingerprint carries scanstride<N> when it is passed.
RL_SCAN_SAMPLE_STRIDE="${RL_SCAN_SAMPLE_STRIDE:-0}"
# Money prices (OBJ-2), written by "18_calibrate_prices.py compare" from two
# of 18's sessions (D-22 f). 03 copies the file into every arm and records
# its hash in the fingerprint; an arm run before it exists is scored without
# J (04: "no prices").
PRICES_FILE="${PRICES_FILE:-$DBBENCH_BUILD_DIR/prices.json}"
# The machine's calibration (owner, 2026-11-08): stage 38 measures this
# machine's q-bar per workload, its prices (kappa among them) and c_set once
# in the machine's life, into MACHINE_CAL_DIR, and seals it there with the
# machine's key (host, machine id, the disk under the databases); stage 36
# then prices every run with it. MACHINE_CAL=off: 36 takes PRICES_FILE,
# RL_QBAR_FILE and TURN_SETTINGS_FILE as given (38's own natives, which run
# before the calibration exists; diagnostics), and records that it did.
MACHINE_CAL_DIR="${MACHINE_CAL_DIR:-$HOME/node_ops/machine-cal/this-machine}"
MACHINE_CAL="${MACHINE_CAL:-on}"
# Every measured run starts on a freshly trimmed SSD (owner, 2026-11-08):
# ext4 tells the drive which blocks are free only at the weekly fstrim, and
# an untrimmed drive slowed flushes 28 -> 49 ms and a native's throughput up
# to 2x over one week, which moves q-bar (ops/s). 03 trims before each run,
# 38 and 38b before each of their db_bench runs. SSD_TRIM=0 skips it (the
# run records "off"); SSD_TRIM_COMMAND is the command, given the mount point.
SSD_TRIM="${SSD_TRIM:-1}"
SSD_TRIM_COMMAND="${SSD_TRIM_COMMAND:-sudo -n fstrim -v}"
ssd_trim() {  # $1 = a path on the filesystem to trim; prints one line, non-zero if it failed
  [[ "$SSD_TRIM" == 1 ]] || { echo "off"; return 0; }
  local path mount out status=0 start
  path="$(realpath -m -- "$1")"
  while [[ ! -e "$path" && "$path" != / ]]; do path="$(dirname -- "$path")"; done
  mount="$(findmnt -n -o TARGET --target "$path" 2>/dev/null)" ||
    { echo "failed: no mount point for $1"; return 1; }
  start="$(date +%s%N)"
  # shellcheck disable=SC2086  # the command is words: "sudo -n fstrim -v"
  out="$($SSD_TRIM_COMMAND "$mount" 2>&1)" || status=$?
  out="$(tr '\n' ' ' <<< "$out" | sed 's/ *$//')"
  if (( status != 0 )); then
    echo "failed (exit $status): $out"
    return 1
  fi
  echo "$out; $(( ($(date +%s%N) - start) / 1000000 )) ms"
}
# 18's read benchmarks (D-15 §3): operations per process.
PRICE_READS="${PRICE_READS:-1000000}"
# 18's sessions (PREREGISTRATION D-22 c): each its own folder, never
# overwritten; "18_calibrate_prices.py compare" turns two into PRICES_FILE.
PRICE_SESSIONS_DIR="${PRICE_SESSIONS_DIR:-$DBBENCH_BUILD_DIR/price-sessions}"
# A run marked diagnostic (D-22 j) may be priced with provisional prices: a
# schema-4 file, or a schema-5 file of one session or of a failed test. 04
# and the plugin config refuse them otherwise, and every output of a run
# priced with them says "provisional prices". The preflight's smoke runs
# (PLUGIN_PLACEHOLDERS=1) are diagnostic by definition.
DIAGNOSTIC_RUN="${DIAGNOSTIC_RUN:-0}"

# PREREGISTRATION D-16 §2: every Programme 1 tree loads the same keys, and a
# longer run lengthens mixgraph only. The count is the rungs' common load in
# config/admission_test.json. Needs PYTHON and PROJECT_ROOT.
programme1_load_operations() {
  "$PYTHON" -c 'import json, sys
r = json.load(open(sys.argv[1]))["rungs"][0]
print(r["size_millions"] * 10**6 * r["load_percent"] // 100)' \
    "$PROJECT_ROOT/config/admission_test.json"
}

# Output. Put DB_ROOT on the storage device being evaluated, not /tmp.
RUN_NAME="${RUN_NAME:-$(date +%Y%m%d-%H%M%S)}"
# CMP-8: comparisons pair runs of one session; recorded in metadata.env.
# Empty: 03 takes the session a resumed RESULTS_ROOT recorded, else RUN_NAME.
SESSION_ID="${SESSION_ID:-}"
RESULTS_ROOT="${RESULTS_ROOT:-results/dbbench_pipeline/$RUN_NAME}"
DB_ROOT="${DB_ROOT:-.dbbench_pipeline_dbs/$RUN_NAME}"
KEEP_DATABASES="${KEEP_DATABASES:-0}"
RESUME="${RESUME:-0}"
ALTERNATE_ARM_ORDER="${ALTERNATE_ARM_ORDER:-1}"

# Trigger-only protocol. This is intentionally not environment-overridable:
# the RL policy decides whether/which level may compact, while RocksDB's
# configured leveled picker chooses the input SST files.
readonly RL_PROTOCOL_VERSION=2
RL_DECISION_INTERVAL_MS="${RL_DECISION_INTERVAL_MS:-50}"
RL_OBSERVE_INTERVAL_MS="${RL_OBSERVE_INTERVAL_MS:-$RL_DECISION_INTERVAL_MS}"
RL_SOCKET_TIMEOUT_MS="${RL_SOCKET_TIMEOUT_MS:-250}"
RL_STRUCTURAL_DIRTY_DEADLINE_MS="${RL_STRUCTURAL_DIRTY_DEADLINE_MS:-250}"
# Minimum score at which a below-threshold compact action is offered by the
# Python mask and granted an optional token by the C++ bridge. One value feeds
# both sides so the learner's action set matches what admission will honour.
RL_OPTIONAL_MIN_SCORE="${RL_OPTIONAL_MIN_SCORE:-0.10}"
# Review decision 6: L0 stays non-deferring during bridge validation, matching
# native leveled behavior on the axis that drives stalls. Set to 1 only for a
# deliberate learned-L0 experiment.
RL_L0_ALLOW_DEFER="${RL_L0_ALLOW_DEFER:-0}"
# D-9 (2026-09-23). The LEARNED arms (rl, unconstrained_rl) may defer a due
# L0. The L0 trigger is the static class's main write/read lever, and under the
# posture above a learned policy could only ever compact L0 EARLIER than
# native, never later -- the write-costly direction, with the write-saving one
# withheld. prior_only and unconstrained_prior_only keep the posture above so
# the D-4/D-5 record stays comparable. On the enforced arm the guard's L0
# limits and its l0_slowdown term still bound the deferral; the unconstrained
# arm shows the lever's unbounded effect.
RL_L0_ALLOW_DEFER_LEARNED="${RL_L0_ALLOW_DEFER_LEARNED:-1}"
# D3a. A `defer` selected while a level was BELOW its trigger expressed no
# judgement about a due level, so it does not bind once the level crosses;
# the level is admitted under the kPosture reason and the transition stays
# valid for replay. Set to "defer" to restore the binding behaviour for the
# ablation. RocksDB already wakes its scheduler on the crossing, so this is
# what removes trigger latency rather than merely shortening it.
RL_CROSSING_POSTURE="${RL_CROSSING_POSTURE:-compact}"
# D6. Seconds over which exploration anneals to its floor, expressed as a
# fraction of expected run duration. A decision-count schedule has been
# invalidated by every repair to the observation cadence so far; wall time is
# invariant to it. 0 keeps the legacy step schedule.
RL_EXPLORATION_ANNEAL_FRACTION="${RL_EXPLORATION_ANNEAL_FRACTION:-0.3333}"
# Fallback when the paired regular arm has not run yet. ALTERNATE_ARM_ORDER
# puts the regular arm second on odd pairs, so this is taken on roughly half of
# all pairs and is not an edge case.
RL_EXPECTED_RUN_SECONDS_PER_MOP="${RL_EXPECTED_RUN_SECONDS_PER_MOP:-30}"
# Measured admission-latency budget (H_i + epsilon). Zero measures and reports
# epsilon without failing on it; set a bound once a run has established the
# distribution on the target machine.
RL_EPSILON_BOUND_MS="${RL_EPSILON_BOUND_MS:-0}"
# Space budget rung the run executes (P0-6 ladder 0 / 0.02 / 0.05 / 0.10).
# Stamped into metadata.env so 07_evaluate_paired.py scores the cell at the
# rung it ran, and passed to the learner so its space hinge is trained
# against the bound it will be judged at. A rung is a separate run of the
# learned arms; regular and prior_only are shared across rungs (Gate 3b).
SPACE_RELATIVE_MARGIN="${SPACE_RELATIVE_MARGIN:-0.02}"
POLICY_SEED_BASE="${POLICY_SEED_BASE:-10000}"
BASELINE_SLO_DIR="${BASELINE_SLO_DIR:-baseline_slo}"
RL_REQUIRE_BASELINE_SLO="${RL_REQUIRE_BASELINE_SLO:-1}"

# db_bench flags every measured run shares: geometry and instruments
# (DBBENCH_COMMON), and the workload's mix, sizes and skew (DBBENCH_WORKLOAD).
# 03 and the preflight's native-parity runs (22) both build their commands
# from these, so ACT-4 is judged at the experiments' geometry. Upstream flags
# only: ACT-4's stock binary must accept every one. 03 validates the skew
# settings before calling this.
dbbench_shared_flags() {
  DBBENCH_COMMON=(
    --threads="$THREADS"
    --key_size="$KEY_SIZE"
    --value_size="$VALUE_SIZE"
    --disable_wal="$DISABLE_WAL"
    --use_direct_reads="$USE_DIRECT_IO"
    --use_direct_io_for_flush_and_compaction="$USE_DIRECT_IO"
    --compression_type=none
    --write_buffer_size="$WRITE_BUFFER_SIZE"
    --target_file_size_base="$TARGET_FILE_SIZE"
    --max_bytes_for_level_base="$MAX_BYTES_FOR_LEVEL_BASE"
    --level_compaction_dynamic_level_bytes=false
    --num_levels="$NUM_LEVELS"
    --max_background_jobs="$MAX_BACKGROUND_JOBS"
    --open_files="$OPEN_FILES"
    --cache_size="$BLOCK_CACHE_SIZE"
    --block_size="$BLOCK_SIZE"
    --bloom_bits="$BLOOM_BITS"
    --soft_pending_compaction_bytes_limit="$SOFT_PENDING_BYTES"
    --hard_pending_compaction_bytes_limit="$HARD_PENDING_BYTES"
    --statistics
    --histogram
    --perf_level=1
    --stats_dump_period_sec="$STATS_DUMP_PERIOD_SECONDS"
  )
  [[ -z "$DBBENCH_TTL_SECONDS" ]] || DBBENCH_COMMON+=(--ttl_seconds="$DBBENCH_TTL_SECONDS")
  DBBENCH_WORKLOAD=(
    --mix_get_ratio="$MIX_GET_RATIO"
    --mix_put_ratio="$MIX_PUT_RATIO"
    --mix_seek_ratio="$MIX_SEEK_RATIO"
    --value_theta="$VALUE_THETA" --value_k="$VALUE_K" --value_sigma="$VALUE_SIGMA"
    --mix_max_value_size="$MIX_MAX_VALUE_SIZE"
    --iter_theta="$SCAN_LENGTH" --iter_k="$ITER_K" --iter_sigma="$ITER_SIGMA"
    --mix_max_scan_len="$MIX_MAX_SCAN_LENGTH"
  )
  if [[ "$WORKLOAD_SKEW" == "1" ]]; then
    DBBENCH_WORKLOAD+=(
      --keyrange_num="$KEYRANGE_NUM"
      --keyrange_dist_a="$KEYRANGE_DIST_A"
      --keyrange_dist_b="$KEYRANGE_DIST_B"
      --keyrange_dist_c="$KEYRANGE_DIST_C"
      --keyrange_dist_d="$KEYRANGE_DIST_D"
      --key_dist_a="$KEY_DIST_A"
      --key_dist_b="$KEY_DIST_B"
    )
  elif [[ "$WORKLOAD_SKEW" == "2" ]]; then
    # keyrange_dist_* stay at db_bench's default 0, so no prefix modelling.
    DBBENCH_WORKLOAD+=(--keyrange_num=1 --key_dist_a="$KEY_DIST_A"
                       --key_dist_b="$KEY_DIST_B")
  else
    DBBENCH_WORKLOAD+=(--keyrange_num=1)
  fi
  # The fork's suite options (D-29 §1), only when on: stock db_bench has
  # none of them. 03 adds --mix_phases itself, sized to each run.
  [[ "$MIXGRAPH_DECOUPLE_QUERY" != 1 ]] ||
    DBBENCH_WORKLOAD+=(--mixgraph_decouple_query=true)
  [[ "$MIXGRAPH_DECOUPLE_SIZES" != 1 ]] ||
    DBBENCH_WORKLOAD+=(--mixgraph_decouple_sizes=true)
  [[ "$MIX_INSERT_RATIO" == 0 ]] ||
    DBBENCH_WORKLOAD+=(--mix_insert_ratio="$MIX_INSERT_RATIO")
}
