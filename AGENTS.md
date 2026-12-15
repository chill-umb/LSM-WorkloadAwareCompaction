# AGENTS.md

This file guides Codex when working in this repository.

## Project memory

At the start of a session in this repository, read
`~/.codex/memories/LSM-WorkloadAwareCompaction/MEMORY.md`.
Consult the linked notes relevant to the task and search the same directory
for additional notes. If the local copy is missing, try `~/project_knowledge/`.

Treat historical results and machine details as dated context. Check current
repository state and the user's latest instructions before acting on them.

## Most important rule

Before starting a conversation, always check the model being used and if the model is Fable 5.1, always confirm whether I want to use this model.

**Never delete any log or any result** (owner, 2026-12-05), on any machine, in any copy, stash or archive.
- **Logs** are every log file: RocksDB's `LOG`, `LOG.old.*`, `rocksdb_LOG*.txt` and `LOG.load`; `host_log*.jsonl`; `run.log`; the decision, transition and trainer logs; `load.out`; and batch, preflight, fleet and transfer logs.
- **Results** are everything a run, batch, calibration, report or diagnosis wrote: summaries, `run_summary.json`, graphs, reports, learner weight snapshots (`weights/*.bin`), manifests, `tree.json`, kits and handoffs.
- **Only these may be deleted, and only on the owner's order:** database files (a tree's `db/` folder, run databases, `suite-dbs`, `machine-cal-dbs`, `.sst` files inside archives), build folders, Python environments and tool installs.
- **Calibration scratch is the exception** (owner, 2026-12-06): a calibration applies only to its own machine, so once it is done its prices are kept and its database files and the RocksDB logs inside them (`machine-cal-dbs`, price trees, cost masters and work copies) are deleted. The calibration's own folder, `~/node_ops/machine-cal/<name>-T<T>`, is a result and stays.
- **Before a machine goes away,** copy its logs and results off and verify the copy.
- **Removing a copy or an archive** is allowed only once every log and result in it is verified, file by file, elsewhere.
- **Compressing logs** replaces files, so it needs the owner's go, and the originals stay until the compressed copy is verified.

## Context length and handoffs

Check current context usage before each reply and during long tasks. When a
check reaches or passes a threshold, take the corresponding action. If usage
jumps past several thresholds, take all outstanding actions in order, once
per context window.

- **200,000 tokens** — Warn the owner and report current usage.
- **220,000 tokens** — Before continuing work, write a handoff for the next Codex session and give the owner its path.
- **230,000 tokens** — Recommend starting a fresh Codex session and include the handoff path again.

- **Measuring.** Use the current Codex context reading when available. In the active session log, use `info.last_token_usage.total_tokens` from the latest `token_count` event after any compaction. The cumulative `total_token_usage` includes earlier calls and overstates current usage. If a reading is unavailable, use the owner’s reported usage or clearly label any estimate as approximate.
- **Where it goes.** Always write every handoff in `~/node_ops/handoffs-codex/` using the filename `<YYYY-MM-DD-HHMM>-handoff.md`. This keeps handoffs outside the repository and leaves a running chain's frozen tree untouched.
- **What it holds.**
  1. **The current situation:** what was done this session, with commits, runs, results and their verdicts; what is running now; and the state of the working tree, especially anything uncommitted or any red test.
  2. **The next immediate task,** with its exact commands.
  3. **The pending implementations and open decisions,** each marked owner's or operator's, with where it is recorded.
  4. **Everything the next session cannot easily rediscover:** paths of reports, diagnostics, archives and logs; gotchas met this session; and questions the owner asked that are not yet answered, with the drafted answer.

## Project

This is research code for **Programme 1: a per-level compaction-trigger controller for leveled RocksDB**. The controller is a separately loaded C++ plugin (`controller/`). It changes only each level's target multiplier and the L0 trigger, through RocksDB's own compaction scores, so RocksDB keeps sole authority over which files are compacted. It minimises a priced cost of write, read and space amplification under a chosen priority (reads, writes or space).

The earlier design, a Python DQN answering `defer`/`compact` per level over a socket (protocol v2, `RLCompactionPicker`, `rl_agent/server.py`), was retired on 2026-09-27. Its code stays until plan step 12 (WP10); its record is the history document.

### Where authority lives

| Topic | File |
| --- | --- |
| Forward plan, gates, acceptance criteria, theory | `docs/PATHWAYS.md` (`docs/PATHWAYS.tex` is a generated LaTeX reading copy; regenerate it whenever PATHWAYS changes) |
| Build plan, work packages, test suites | `docs/IMPLEMENTATION_PLAN_PROGRAMME1.md` |
| Dated decisions, predictions made in advance, gate verdicts | `docs/PREREGISTRATION.md` |
| Research objective contract | `config/research_objective_contract.json` (machine-readable Programme 1 values; the prose is `docs/PREREGISTRATION.md` D-13) |
| Experimental controls, paper setup text | `docs/EXPERIMENTAL_SETUP.md` (as of 2026-09-12 and contract v3; not yet updated for Programme 1) |
| Historical record | `PROJECT_HISTORY_AND_SYSTEM_DESCRIPTION.md` |
| Pipeline operation | `scripts/dbbench_pipeline/README.md` |

- **`docs/PATHWAYS.md` is the only forward plan.** It holds only theory, specification and done/not-done status. Nothing else defines what to do next. Its vocabulary: `A-Impl-N`, Gates `N0`–`N6`, and criteria prefixed OBJ, ACT, PROP, ARCH, WL and CMP.
- **`docs/PREREGISTRATION.md` holds every dated decision and verdict.** Put new ones there, never in PATHWAYS. Its commit date is the only proof that a decision predates the runs it governs, so it must stay tracked, and an entry is never changed after a run it governs: a new decision is a new dated entry. On 2026-10-01 the owner had D-1..D-12 and the old verdict records condensed to summaries; D-13 to D-16 are unchanged, byte for byte, and the full text before condensation is `git show cb45743:docs/PREREGISTRATION.md`.
- **`PROJECT_HISTORY_AND_SYSTEM_DESCRIPTION.md`** is the record of the retired programme, condensed on 2026-10-01 (full text at `cb45743`). Every section number cited elsewhere is kept, §12 stays unused, and §18.1 holds the programme summary moved from PATHWAYS' former Appendix R.
- **The objective contract is `config/research_objective_contract.json`** (Programme 1, 2026-09-30). Contracts v1–v3 were deleted on the owner's instruction on 2026-09-30 and are recoverable from commit `5bea343`. Edit the file in place with a written reason, never make a versioned copy, and never change it after seeing a gate's outcome.

## Commands

### Build

**Do not build RocksDB on this machine.** Builds happen on the Chameleon node (CHI@NCAR, Zen 5). The sanctioned local check is syntax-only against the compile database of the root CMake tree `build/` (the root `CMakeLists.txt` only configures `lib/rocksdb`, for this purpose):

```bash
g++ -fsyntax-only $(...flags from build/compile_commands.json...) lib/rocksdb/db/<file>.cc
```

Check every changed fork file with both the Debug flags and the Release flags (`-fno-rtti -DNDEBUG`, because 01 builds with `USE_RTTI=AUTO`). `controller/tests/run_local.sh` builds and runs the plugin's own tests locally (owner exception, 2026-10-01); RocksDB itself is never built here.

On the node (Ubuntu/Debian only, run from the repo root), the pipeline's steps build everything:

```bash
git submodule update --init --recursive
scripts/dbbench_pipeline/00_setup_machine.sh   # once: apt deps, GCC 14, CPU settings (kept across reboots), linger, venv; `check` changes nothing
scripts/dbbench_pipeline/00_setup_machine.sh workers [check]   # from the prime: every machine in worker_private_ip.txt at once (repo copied, then 00 there)
CONFIRM_PREFLIGHT_VERIFICATION=YES scripts/dbbench_pipeline/01_preflight.sh workers   # from the prime: every listed machine's preflight, in tmux there
CONFIRM_MACHINE_CALIBRATION=YES scripts/dbbench_pipeline/02_calibrate_machine.sh workers config/calibration_spec.json   # from the prime: each machine's T values, per the spec
CONFIRM_PREFLIGHT_VERIFICATION=YES scripts/dbbench_pipeline/01_preflight.sh   # rebuilds librocksdb, db_bench and the plugin, then the checks
```

The builds themselves are `scripts/dbbench_pipeline/lib/build_rocksdb.sh` and `build_db_bench.sh` (CMake, Release, tests off).

**Config and this checkout.** `scripts/dbbench_pipeline/lib/config.sh` holds every default; all are overridable from the environment.
- Defaults are `DBBENCH_BUILD_DIR=build-dbbench` and `PYTHON_VENV=.venv-dbbench`. **This checkout has `.venv/` and `build-bench/` instead** — a CMake tree of `lib/rocksdb` containing `db_bench`.
- `ROCKSDB_PORTABLE=znver5` pins the march; it needs GCC 14.1+ or Clang 19+ and has a toolchain preflight.
- `DBBENCH_CPUS=0-7` and `CONTROLLER_CPUS=8` pin the engine and the controller to disjoint cores.
- Fixed multipliers are an arm, `static:<name>`, with the vector in `STATIC_PROFILE_<name>` (":"-separated, one per level, entry 0 = 1); it becomes db_bench's `--level_target_multipliers`, the fork's `level_target_multipliers` option (WP1).

**Rebuilding.** `lib/run_experiment.sh` never builds anything; `10_run_batch.py` runs the preflight first, which rebuilds (a new identity every time). After editing fork C++ or `controller/`, the next preflight rebuilds them.

RocksDB's own conventions are in `lib/rocksdb/CLAUDE.md`: registering new `.cc` files in `src.mk`, `CMakeLists.txt`, `Makefile` and BUCK; make targets; `make format-auto`. Its test-writing guidance applies to the fork's own test files (see Tests below).

### Tests

**Every piece of Programme 1 code ships with tests, and no multi-hour node run
starts until the preflight passes.** This replaces the 2026-09-13 "no tests"
rule (owner, 2026-09-29). The owner wants every bug found in minutes, not after
an 18-hour run.

The suites come in three tiers. Their layout and full case list are in
`docs/IMPLEMENTATION_PLAN_PROGRAMME1.md` §6, which is the specification until
they exist.

1. **Local, seconds, before every commit.**
   - Python `unittest` suites, stdlib only, in a `tests/` folder beside the
     code they cover (`rl_agent/tests/`, `scripts/dbbench_pipeline/tests/`);
     `scripts/dbbench_pipeline/lib/run_python_tests.sh` runs both.
   - `-fsyntax-only` for every changed C++ file.
2. **Node, build.**
   - The fork's own gtest files and the controller plugin's tests.
   - Built in a separate Debug tree, so RocksDB's `assert`s fire.
3. **Node, preflight.**
   - A short end-to-end run: build, plugin, trainer, logs and evaluator
     (`01_preflight.sh`).
   - It writes a marker bound to the `db_bench`, plugin and code hashes.
   - Every long-run driver checks for a matching marker and refuses to start
     without one.

**Where fork tests go.** Fork tests live in new files of the fork's own, such
as `db/level_target_multipliers_test.cc`, registered like any `.cc`. RocksDB's
upstream test files stay exactly as upstream ships them.

**When a test fails.** Fix the code. Change a test only when the specification
in `docs/PATHWAYS.md` changed, and name that change in the commit.

**Suites and gates do different jobs.** A green suite shows the code does what
the specification says. The gates in PATHWAYS decide the research claims. Both
are required.

## Running experiments

`scripts/dbbench_pipeline/README.md` gives the exact commands. The top level of `scripts/dbbench_pipeline/` is the research loop; everything it calls is in `lib/`:
1. Once per machine: `00_setup_machine.sh`, then `01_preflight.sh` (tiers 1–2, ACT-1, the evaluator smoke; no parity runs since 2026-12-05, the turn_vdn smoke with the plugin's fallbacks, the workload suite; it writes the `PREFLIGHT_PASSED` marker), then `02_calibrate_machine.sh` (the machine's prices, q̄ and `c_set`, sealed).
2. Every batch: a kit in `~/node_ops/workers/<date>-<name>/` with `RULES.md` and `spec.json` (arms, settings edits, workloads, priorities, per-machine blocks); from the prime `11_machines.py <spec> deploy`, `start`, `status`, `collect`. Each machine runs `10_run_batch.py` (preflight, the queue checked whole, the blocks, the checks, the run summaries).
3. Every batch ends in `12_report.py`'s standard report, `~/node_ops/reports/<name>/report.md` (summary, problems, the per-workload and priority tables, appendix). Report results in that format.

**Starting and resuming**
- Every runner requires `CONFIRM_*=YES` before it will start.
- `RESUME=1` skips only arms that have a `COMPLETED` marker. Partial result directories are never deleted automatically.
- `lib/run_experiment.sh` refuses to start while a stray `db_bench` is running, and refuses runs above 2M operations without a matching preflight marker (exit 7).
- Never pull or edit on the node while a long run is going: the marker hashes `rl_agent/`, `controller/` and `scripts/dbbench_pipeline/`.

**Arms and workloads**
- Arms: `native`, `static:<name>`, `hold` and `turn_vdn` (the plugin). The old arms (`regular`, `oracle`, the socket-server DQN arms, `rules`, `prior`, `learned`, `learned2`, the factored `turn`) were removed from the pipeline on 2026-12-01; the plugin's C++ modes and `rl_agent/` keep their code.
- The workloads are the D-29 suite W1–W5 (W1 UDB `Assoc`, D-1; W2 a 95/5 power-law mix, D-13, never call it Zipfian; W2 has no scans).
- Direct I/O is pinned **off** (`dio0`): 2,750 ops/s direct against 58,332 buffered at 10M/T=2 on the node, a 21× penalty.

**Disk**
- A failed run keeps its database, roughly 1 GB per million operations.
- Put `DB_ROOT` on the device you are measuring, never on tmpfs `/tmp`.

## Architecture

```
db_bench --rl_plugin=<librl_controller.so> --rl_host_log=<path>
  └─ RLControllerHost             lib/rocksdb/db/rl_controller_host.*, include/rocksdb/rl_controller_host.h
       ├─ tree snapshot, published by the pressure observer only while a plugin is attached
       ├─ host log: H after every flush and compaction, job begin/end records, settle/measure/drain stamps
       └─ controller/ plugin: state, masks, actions, prior, rules, policy, attribution, decision log
            └─ one batched SetOptions(level_target_multipliers, level0_file_num_compaction_trigger)
```

- **The controller only moves scores.** It sets multipliers and the L0 trigger and never names a file. RocksDB's native leveled picker keeps its score ordering, file choice, clean-cut expansion and overlap checks. File-level control (the old protocol v3) was rejected; don't bring it back.
- **Nothing slow runs under the DB mutex.** No inference runs while it is held; the plugin decides on its own thread.
- **Plugin modes:** the pipeline runs hold-only (parity, ARCH-5) and turn (the `turn_vdn` arm); the plugin's rules, prior-only, learned and learned2 modes are no longer run.
- **Level target multipliers are applied in `PrepareForVersionAppend`.** Every new version copies the `level_target_multipliers` option into `capacity_scales_`, which `MaxBytesForLevel` multiplies in; L0 is never scaled (A-Impl-1). `ColumnFamilyData::ValidateOptions` rejects bad vectors at open and in `SetOptions`, and `db/level_target_multipliers_test.cc` covers it.
- **Tickers are cumulative since open.** db_bench's `resetstats` does not reset them (D-11). The evaluator differences them between host-log stamps; never read a raw ticker as a measured-phase figure.

### Python

- `rl_agent/` is still the retired protocol-v2 DQN (`server.py`, `multilevel.py`, `lagrange.py`, `agent.py`). Plan step 10 replaces it with `trainer.py`, `reward.py`, `model.py` and `membership.py`, and deletes `server.py`, `multilevel.py` and `lagrange.py` (plan §4). Its reward and mask history is PREREGISTRATION D-9..D-12.
- The evaluator is `scripts/dbbench_pipeline/lib/`: `run_summary.py` (one run priced in 64,000-operation windows, its cost parts, clean-up and time view), `summarize_runs.py` (`collect_arm`: db_bench's RA, WA, SA, latency, throughput over the measured phase), `host_log.py`, `compaction_measurements.py`, and `research_objective.py`, which loads the frozen contract; `12_report.py` compares the runs.
- **Before adding any priced or constrained term, check that its value and its limit are the same quantity, from the same instrument, over the same phase.** Seven instruments failed that test in the old programme (history 14.21–14.24).

## Repo gotchas

- **`.gitignore` hides new files.** It ignores whole categories (`*.json`, `*.txt`, `*.tex`, `scripts/*`) and then re-includes specific paths with `!` rules. New JSON configs and scripts in new directories end up untracked without warning — add a `!` rule for them. Already-tracked paths are unaffected, so the hazard is invisible until a file you expect never shows up in `git status`; `docs/PREREGISTRATION.md` went missing through four commits that way. `docs/` itself is not ignored and needs no `!` rule; `.claude/` is ignored entirely.
- **`core.fileMode=false`** (the drive shows every file as 755): a new script needs `git add --chmod=+x`.
- **Some tools skip all the RL C++.** The root rule `**/db/**` is meant for database working directories. Git doesn't apply it inside the submodule. Tools that apply the root `.gitignore` recursively, such as graphify, skip `lib/rocksdb/db/`, which is where all the RL C++ lives. If a search comes back empty, search `lib/rocksdb/db/` explicitly.
- **All RocksDB changes are in the `lib/rocksdb` submodule.** It is the fork `chill-umb/rocksdb`, and the working branch is `rl-compaction-policy-new`.
  - Commit inside the submodule first, then bump the submodule pointer in the root repo.
  - The research contract pins the RocksDB base at `7ea2d73`, and later commits must record their parent.
  - The `*.cc.d` files next to the sources are make dependency outputs.
- **The fingerprint string in `lib/run_experiment.sh` and the regex in `scripts/dbbench_pipeline/lib/fingerprint.py` must stay in lockstep.** `parse_fingerprint_options` is anchored with `fullmatch` and rejects unknown trailing fields. Any new fingerprint field needs the parser updated; emit the segment conditionally if existing runs must stay poolable (this is why the `ltm` segment appears only when multipliers are set; `tests/test_fingerprint.py` checks the pair).
- **RocksDB's `JSONWriter` has no bool overload**, so `status.ok()` and `rl_drain` reach the event log as `1`/`0`. Never test `is True` against an event-log field; use the tolerant form `in (True, 1, "true", "1")` that `lib/summarize_runs.py` already uses.
- **Result layout has a `repeat-NN/` level only when `REPEATS > 1`.**
- **The hull is bound to its binary.** The evaluator refuses to pool across `dbbench_sha256`. Any criterion comparing a policy against the hull needs the hull re-measured on whatever binary finally runs that policy.
- **Put repeated pipeline logic in `lib/` or a step script, not a pasted heredoc or a per-batch kit script**: a batch's kit holds only its rules, spec, settings and any feature-specific check.
- **Text a machine compares byte for byte keeps its old wording:** `00_setup_machine.sh`'s boot unit and bashrc line, and `lib/node_tuning.sh` (installed as `/usr/local/sbin/lsm-node-tuning`). Changing them fails `00`'s check on every machine set up before until it is set up again.

## graphify

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

Rules:
- For codebase questions, first run `graphify query "<question>"` when graphify-out/graph.json exists. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- The graph may not cover `docs/` or `lib/rocksdb/db/` (see Repo gotchas). Read those files directly.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).


## Talking Guidelines

# Rules:
- Whenever you create a report, document, analysis or handoff, give the owner its full absolute filesystem path in plain text. Do not use links or abbreviate the path with `~`.
- Talk in plain simple English, rather than using jargons
- Assumne the person you are talking to is a CS student who only has a basic grasp of LSM Tree concepts, so frame your responses so that the person can       understand your responses properly
- If Jargons are necessary, provide a short explanation in simpler terms
- For each response, outline the next immediate task to perform. If some command needs to be executed in the cloud machine, provide the command.
- For each result, provide a verdict whether the result is good or bad according to the corresponding acceptance criteria in PATHWAYS
