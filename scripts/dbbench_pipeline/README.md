# db_bench experiment pipeline

The scripts at this level are the steps of the research loop, plus the one-time machine setup. Everything
they call is in `lib/`. Run every step from the repository root. The README before this layout (2026-12-01)
is `git show 6ed3323:scripts/dbbench_pipeline/README.md`; the map from the old stage numbers is at the end.

## The loop

All three `workers` modes (`lib/workers.sh`) read `worker_private_ip.txt` in the repository: one machine per line,
`<index> <ip>` (or a bare IP), blank lines and `#` comments skipped; a listed address of the prime runs on the prime.
They need `CONFIRM_PREFLIGHT_VERIFICATION=YES` / `CONFIRM_MACHINE_CALIBRATION=YES` as the single-machine runs do. The
long ones keep going on the machines if the prime's terminal closes; running the same command again waits for the
running sessions. Logs: `~/node_ops/fleet/<step>-<time>/<ip>.log` on the prime.

The calibration spec (`config/calibration_spec.json`, checked by `lib/calibration_spec.py`): `"workloads"` (W1-W5)
and `"machines"`, each machine's index in `worker_private_ip.txt` with its T values (`{"1": [2, 3], "2": [4]}`);
optional `"ops_m"` (40), `"name"` (`this-machine`: a batch finds `this-machine-T<T>` by itself; another name, its
spec names the folder), `"setting"` (`128:4`), `"base_prices"`, `"prices"` (`~/node_ops/prices/...v5.json`) and
`"preflight"` (1; 0 = the machines have no pass marker). Calibration reads `c_set` from the preflight's step 5, so the
preflight comes first.

| When | Step | Where | What it does |
|---|---|---|---|
| once per machine | `00_setup_machine.sh [check]` | each machine | packages, GCC 14, CPU settings kept across reboots, venv; `check` changes nothing |
| new machines | `00_setup_machine.sh workers [check]` | the prime | every machine in `worker_private_ip.txt` (one per line, IP last), all at once: copies the repo (no `db/`, preflight evidence, keys) and `~/node_ops/prices`, runs `00` there; one SUCCESS/FAILED line per machine as it ends |
| first, then every round | `01_preflight.sh` | each machine | rebuilds RocksDB, db_bench and the plugin, runs the tests and short test runs, writes the pass marker |
| new machines | `01_preflight.sh workers` | the prime | the preflight on every machine of `worker_private_ip.txt` at once, each in tmux `fleet-preflight` there; one line per machine as it ends, with the steps it skipped |
| once per machine | `02_calibrate_machine.sh` | each machine | measures the machine's prices, q̄ per workload and `c_set` (~2.5 h), sealed to the machine |
| new machines | `02_calibrate_machine.sh workers config/calibration_spec.json` | the prime | each machine the spec names calibrates its T values one after another (tmux `fleet-calibrate` there), into `~/node_ops/machine-cal/<name>-T<T>`; one line per machine as it ends |
| every round | `10_run_batch.py SPEC MACHINE` | each machine | one machine's part of a batch: preflight, the whole queue checked, the blocks, the checks, the run summaries |
| every round | `11_machines.py SPEC deploy\|start\|status\|collect` | prime | drives every machine of the spec |
| every round | `12_report.py SPEC` | prime | the standard report |

A round:

1. Diagnose the last report offline (`~/node_ops/diag/<date>-<name>/`), change the code, run the local
   tests (`scripts/dbbench_pipeline/lib/run_python_tests.sh`, about a minute), and commit. Deploy refuses
   uncommitted code.
2. Write the batch's kit in `~/node_ops/workers/<date>-<name>/`: `RULES.md` (the rules, written before any
   run), `spec.json`, the arms' base settings files, `action_bounds.json`, `controller_rules.json`, and any
   extra check scripts.
3. From the prime:
   ```bash
   S=~/node_ops/workers/<date>-<name>/spec.json
   scripts/dbbench_pipeline/11_machines.py $S deploy   # code + kit to every machine, then a stub run on each
   scripts/dbbench_pipeline/11_machines.py $S start    # 10_run_batch.py in tmux session <name> on each
   scripts/dbbench_pipeline/11_machines.py $S status   # one line per machine; the log is ~/node_ops/<name>.log
   scripts/dbbench_pipeline/11_machines.py $S collect  # run summaries to the prime, then 12_report.py
   ```
   The report is `~/node_ops/reports/<name>/report.md`, with every number in `report.json`.

`deploy` checks the whole queue on every machine before anything runs (`10_run_batch.py --stub`). That
includes every block's start K against the plugin's `[k0_min, k0_cap]` and the turn arm's K ladder: a
start the plugin would refuse is caught here, not after the batch.

## The batch spec

```json
{"name": "v3b-20261130", "ops_m": 40, "beta_star": 10, "ttl": 0,
 "workloads": ["W1", "W2"], "priorities": ["write", "read"],
 "time_limit_min": 620, "disk_floor_gb": 100,
 "action_bounds": "action_bounds.json", "controller_rules": "controller_rules.json",
 "env": {"DECAY": 0, "PRIOR": 0, "COMPACT_FLOOR": 1, "LEVEL_READS": 1, "LEARNER_STOP_TIMEOUT_SECONDS": 3600},
 "arms": [
  {"tag": "v3n", "role": "native", "arm": "native", "about": "RocksDB as shipped"},
  {"tag": "v3c", "role": "control", "arm": "turn_vdn", "about": "L0-only controller",
   "base": "base.ctl.json", "env": {"L0_BILL": 1}},
  {"tag": "v3f", "role": "treatment", "arm": "turn_vdn", "about": "v3 read forecast, fixed cut-off",
   "base": "base.b15q4.json", "set": {"trainer.read_model_closed": "fixed"}, "scan_stride": 16,
   "checks": ["{py} {kit}/smoke_check_v3b.py {run} - --light"], "smoke_checks": ["..."]}],
 "smoke": {"ops_m": 2, "arms": ["v3f"], "set": {"trainer.read_model_turns": 32}},
 "machines": [{"name": "pr", "ip": "172.20.0.241", "seed_base": 10000,
               "blocks": [{"T": 2, "L1": 128, "K": 4, "estimate_min": 179}]}]}
```

- **Arms.** Exactly one `native` (every arm is compared with it), at most one `control` (the treatments are
  also compared with it), and any number of `treatment`s. An arm is `native`, `hold`, `turn_vdn` or
  `static:<name>` (give the vector as `env` `STATIC_PROFILE_<name>`).
- **Reusing natives.** The native arm may name an earlier batch's runs instead of running its own:
  `"reuse_trees": "natives-20261129/suite-trees"` and
  `"reuse_runs": "natives-20261129/suite-{W}/{setting}/40M/T{T}/native"` (folders under `<repo>/db`). Before each
  block, the setting's tree is hard-linked into this batch's `suite-trees` and each workload's completed native is
  copied, without its summaries, into this batch's native folder; the block then reuses the tree and skips those
  natives. A setting without such a native runs its own. A native is reused only with its tree: a setting
  whose earlier tree is missing or had its database removed (`DATABASE_REMOVED`, no `db/`) builds its own tree and
  runs its own natives, and `reuse_runs` needs `reuse_trees`. A tree built by another db_bench opens only if the
  spec's `env` names that build in `TREE_ACCEPT_DBBENCH_SHA256` (the same source built twice). The report lists
  every binary it priced.
- **Settings.** A `turn_vdn` arm's settings are its `base` file, then its `set` edits (dotted keys), then
  the machine's measured `c_set`, then its `unset` keys (a list of dotted keys) removed. They are written
  to `~/node_ops/<name>/settings/` and checked to differ from the base in those keys only.
- **Env.** The spec's `env` goes to every run (`run_experiment.sh` flags); an arm's `env` overrides it.
- **Checks.** `checks` run after each of the arm's runs, `smoke_checks` after its smoke run. Placeholders:
  `{run}` the run folder, `{kit}` the spec's folder, `{py}` the venv's Python, `{prices}` the machine's
  prices file, `{tag}` the arm's tag.
- **Blocks.** A block is one start setting (T, L1 MiB, K) on one machine, with one seed (`seed_base` +
  1000 × its index). It builds the setting's tree, runs each workload's native, then for each workload and
  priority the control and the treatments. A block starts only while minutes elapsed + `estimate_min` ≤
  `time_limit_min` and the results disk has `disk_floor_gb` free.
- **Smoke.** The `smoke` runs after the first block's natives. Each smoke arm runs on that block's tree,
  at `smoke.ops_m` with `smoke.set` on top of its settings, under `check_turn_run.py --strict`. A failed
  smoke stops that machine.
- **Machines.** A machine's calibration is its own sealed one: `~/node_ops/machine-cal/this-machine-T<T>`
  where it calibrated several T, else `this-machine`. A spec may name one (`"calibration"`).
  `"preflight": false` runs that machine with `--no-preflight` (the owner's call; the preflight has no parity
  runs since 2026-12-05).

Results go to `db/<name>/<tag>-<priority>-<W>/T<T>-l1<MiB>-k<K>/<ops>M/T<T>/<arm>/`. The runner's log is
`~/node_ops/<name>.log`; its last lines are `SKIPPED=<blocks not started>` and `EXIT=<failed runs>`, or
`EXIT=PF_FAIL | QUEUE_INVALID | SMOKE_FAILED`.

**After every run** the runner checks:
- the run's exit code;
- ttl (command, RocksDB LOG and fingerprint);
- the command equals the native twin's (paths, tags, plugin flags, operation counts, scan stride and
  multipliers aside);
- a controller run's plugin config against its settings and seed;
- `check_turn_run.py` (reported);
- the trainer's lag;
- the arm's `checks`.

A failed run is logged and the queue goes on. After the queue, `lib/run_summary.py` writes
`run_summary.json` beside every run.

## The report

`12_report.py` writes the same sections every time:

1. **Header:** commits, binary, machines, arms, and what every column means.
2. **Summary:** per workload, priority and compared arm, how many cells it was cheaper than its comparator
   in, with the median and range of the difference, and how many it was cheaper than the native in.
3. **Problems:** every run not scored (with why) or missing, every block not run, and every run charged
   other prices than it is priced with. Grouped per block.
4. **Tables:** per compared arm, workload and priority, one row per T and start setting:
   T | start K | start L1 | end K (control / arm) | control vs native RA/WA/SA % | cost % | Get/Put/Scan/Tput %
   | arm vs control RA/WA/SA % | cost % | Get/Put/Scan/Tput %.
5. **Appendix:** per cell, the arm − control cost split (read, write, space, clean-up; % of the control's
   cost), the time view vs the control (foreground, background, wall), the K path, the level size paths and
   the trainer lag.

**Cost** is the cost the learners minimise: the run's priced work plus the priced clean-up still owed when
it ended. All runs of a cell are priced with one price set: the machine's calibration and that priority's
weights at `beta_star`, as `plugin_config.compose` gives a turn_vdn arm. RA is files checked per Get, WA is
write amplification over the measured phase, SA is space amplification, and latency is the mean per
operation.

Re-reporting an old batch: write its spec, then `11_machines.py $S collect`, which prices any run without a
summary. Batch v3b's re-report reproduces its hand-made tables row for row.

## Arms and flags

| Arm | What runs |
|---|---|
| `native` | RocksDB's leveled compaction as shipped; scans are never sampled |
| `static:<name>` | the same with fixed multipliers `STATIC_PROFILE_<name>`; one T and size per matrix |
| `hold` | the plugin in hold-only mode (never acts: ARCH-5's parity arm), or a scheduled change (`HOLD_APPLY_*`, diagnostic) |
| `turn_vdn` | the turn learner (`controller/turn.h`), one agent per level; `rl_agent/learner/turn_trainer.py` learns during the run; cold every run |

The `turn_vdn` flags (`config.sh` has the details) are:
- `DECAY`: anchor decay; 0 is diagnostic only.
- `PRIOR`: the L0 prior.
- `L0_BILL`: L0's own bill, with `turn_acting` 1.
- `COMPACT_FLOOR`: compact masked at the lowest K rung.
- `LEVEL_READS`: the per-level read log; logging only.

The turn settings' optional plugin flags are `turn_compact_step`, `turn_guard_added`,
`turn_l0_explore_own`, `turn_deep_explore_trained` and `turn_hold_ref`.

## Workloads (PREREGISTRATION D-29)

| | Profile | Family (contract, q̄) | Keys | Mix |
| --- | --- | --- | --- | --- |
| W1 | `w1-assoc` | `assoc` | D-1's Assoc fit | 0.806 Get / 0.159 Put / 0.035 Seek |
| W2 | `w2-read-heavy` | `powerlaw_get95` | power law | 0.95 Get / 0.05 Put (no scans) |
| W3 | `w3-update-heavy` | `powerlaw_put90` | W2's power law | 0.1 Get / 0.9 Put |
| W4 | `w4-growth` | `growth_insert90` | uniform; inserts of new keys | 0.1 Get / 0.9 insert |
| W5 | `w5-phased` | `phased_uniform` | uniform | thirds: Put/Get 0.9/0.1, 0.5/0.5, 0.1/0.9 |

- **Long suite runs.** These are runs above `PREFLIGHT_SHORT_RUN_MAX_M`. They have the suite's shape
  (`SUITE_*` in `config.sh`: 20M keys, 40M operations, 16 MiB buffer, 4 MiB files, 8 MiB cache, open
  files -1, 32 GiB cap), start from a preloaded tree, and need the preflight's suite step.
- **Trees.** `lib/preload_tree.sh` builds one tree per setting, bound to the db_bench binary that built it.
  `lib/run_experiment.sh` opens a checked copy of it inside the memory cap.

## Rules that keep runs comparable

- **No long run without a passed preflight** for this binary and this code. The marker hashes db_bench
  with its library, the plugin, and `rl_agent/`, `controller/` and `scripts/dbbench_pipeline/`. A rebuild
  always gives a new identity, and trees and natives never pool across identities.
- **TRIM.** Every run starts on a freshly trimmed SSD (`SSD_TRIM`, owner 2026-11-08). A failed TRIM stops
  the matrix.
- **No edits on a machine while its batch runs** (the marker, and bash re-reads a running script).
- **CPUs.** `DBBENCH_CPUS=0-7` and `CONTROLLER_CPUS=8`. CPUs 8–15 share an L3 cache with the controller,
  so run no analysis on a machine while its batch runs; the run summaries are made after the queue.
- **Space.** A failed run keeps its database (about 1 GB per million operations). Keep the results disk
  off tmpfs.

## lib/

| File | Role |
|---|---|
| `run_block.sh` | one start setting on one machine: its tree, then the asked arms, priorities and workloads |
| `run_experiment.sh` | one matrix of db_bench runs (arms, sizes, T), with every check of a run |
| `preload_tree.sh`, `tree_identity.py` | a setting's preloaded tree, and its identity |
| `build_rocksdb.sh`, `build_db_bench.sh`, `build_test_trees.sh`, `build_stock_db_bench.sh` | the builds the preflight runs |
| `check_actuation.py`, `check_native_parity.sh/.py`, `check_suite_generator.sh` | the preflight's checks (ACT-1, the suite generator); parity (ACT-4/ARCH-5) by hand only since 2026-12-05 |
| `check_plugin_run.py`, `check_turn_run.py`, `level_reads.py` | a controller run's checks (logs, masks, ACT-3, fallback; the turn learner's pushes, ARCH-1, ARCH-6) |
| `run_summary.py`, `batch_spec.py` | one run's standard summary and the cross-run sums; the spec |
| `summarize_runs.py` | db_bench's own numbers per run (summary.csv: RA, WA, SA, latency, throughput, stalls) |
| `machine_calibration.py`, `cost_model_runs.sh`, `calibration_v2.py`, `provisional_prices_v2.py`, `calibrate_prices.py`, `price_trees.py`, `cost_model_v2.py` | the machine calibration and cost model 2 |
| `plugin_config.py`, `fingerprint.py`, `host_log.py`, `compaction_measurements.py`, `research_objective.py`, `pipeline_stats.py`, `preflight_marker.py` | the plugin's config, a run's identity and logs, the contract, the marker |
| `config.sh`, `chain_common.sh`, `node_tuning.sh`, `run_python_tests.sh` | defaults, shared shell, boot-time CPU settings, the tier 1 suites |

## Tests

- **Tier 1 (local, about a minute):** `scripts/dbbench_pipeline/lib/run_python_tests.sh`. It runs the
  `rl_agent` and pipeline suites with `-t scripts/dbbench_pipeline`, which puts `lib/` on the path through
  `tests/__init__.py`.
- **Tier 2:** the fork's and the plugin's own tests, built by `01_preflight.sh` in a Debug tree.
- **Tier 3:** the preflight's short runs.

## Old stage numbers

| Old | New |
|---|---|
| 00_install_dependencies.sh | 00_setup_machine.sh |
| 13_run_preflight_verification.sh | 01_preflight.sh |
| 38_calibrate_machine.sh | 02_calibrate_machine.sh |
| kits' run_*.sh, 36_rl_batch.sh, 33_suite_chain.sh | 10_run_batch.py (36 is now lib/run_block.sh) |
| kits' deploy_*/start_*/status_* | 11_machines.py |
| diag price_*/readout_*/tables_* | 12_report.py, lib/run_summary.py |
| 01, 01b, 01c, 02 | lib/build_rocksdb.sh, build_test_trees.sh, build_stock_db_bench.sh, build_db_bench.sh |
| 03_run_experiments.sh | lib/run_experiment.sh |
| 04_generate_graphs.py | lib/summarize_runs.py |
| 18_calibrate_prices.py, 20, 22, 28, 30, 31, 32, 37, 38_machine_calibration.py, 38b | lib/calibrate_prices.py, check_actuation.py, check_native_parity.*, check_plugin_run.py, provisional_prices_v2.py, preload_tree.sh, check_suite_generator.sh, check_turn_run.py, machine_calibration.py, cost_model_runs.sh |
| 07, 10, 18.sh, 19, 21, 23–27, 29, 34, 35, frontier_analysis, gate_n1_reports, gate_n2_plan, step_plan | deleted (2026-12-01): Gate N1/N2 chains, paired evaluation, the retired arms' checks, step chain, telemetry |

**Retired arms (2026-12-01).** These are `regular`, `oracle`, the socket-server DQN arms, `rules`, `prior`,
`learned`, `learned2` and the factored `turn`. The plugin's C++ modes and `rl_agent/` keep their code.
