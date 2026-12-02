# Bootstrapped heads for the deep levels

Design note, 2026-12-02. It describes the code behind the plugin settings `turn_heads`, `turn_head_turns` and
`turn_head_agree`, and the trainer setting `head_prior_scale`. It also lists the settings chosen for the first
batch. It is not a plan: `docs/PATHWAYS.md` remains the only forward plan.

## 1. The problem

The deep levels' learners undo their own moves before those moves can show an effect. The evidence comes from
62 runs (W1 read, W1 write and W2 read; `~/node_ops/diag/2026-12-02-moveeff/out/persistence.txt`):

| Level | Median turns a new setting lasts | Undone by the level's next change | Lasting 64+ turns |
|---|---|---|---|
| L0 (trigger K) | 1–2 | 70–92% | 0–4% |
| L1 | 4–16 | 56–76% | 2–16% |
| L2 | 4–16 | 52–74% | 5–22% |
| L3 | 4–16 | 60–78% | 10–22% |

A deep-level effect takes 16–64 or more turns to reach the cost: a raise of K in W1 write pays only after turn
16, and the deep read effects need 64 turns or more. The net's own greedy moves are undone as often as its
random tries. Within one run, a held setting is the only kind of move whose effect can be measured.

## 2. The design

The design follows Osband et al., *Deep Exploration via Bootstrapped DQN* (NeurIPS 2016), and Osband et al.,
*Randomized Prior Functions for Deep Reinforcement Learning* (NeurIPS 2018).

- **Heads.** Each level from L1 down has one shared body and `H` output heads. A head is a separate output layer
  of four values: one opinion of what each action is worth. L0 keeps its single net.
- **A coin per head (bootstrap mask).** When the trainer stores a hold, it flips one coin per head, with
  probability 0.5 (`BOOT_P`), from a random stream of its own seeded from the trainer's `seed`. Head `k` learns
  only from the holds whose coin `k` came up, with its own double-DQN target. A training batch is drawn exactly as
  before. The loss is the Huber loss over the (hold, head) pairs whose coin is 1.
- **A fixed random prior per head.** Each head has a random net of the body's shape that is never trained; the
  head's value is its trained output plus `head_prior_scale` times its prior's output. The trained output layer
  starts at 0, as before, so at the start the heads differ only by their priors. The data overrides the priors as
  it arrives.
- **One active head per level.** The plugin acts greedily on one head per level. It redraws that head uniformly
  from the level's own random stream at the run's first turn line, and then at every turn line `t` with
  `t % turn_head_turns == 0`. A level therefore follows one consistent opinion for `turn_head_turns` turns, long
  enough for a slow effect to show.
- **No random tries below L0.** Levels with heads take no eps-greedy tries: where the heads disagree, that
  disagreement is the exploration. L0 keeps its own coin, drawn from the same stream as before.
- **Agreement rule (optional, `turn_head_agree` q).** A level whose active head picks a move keeps it only if at
  least a share q of its heads score that move above hold; otherwise it holds. The shares are logged even when
  the rule is off.

The design adds no new information. It makes the information that one run already holds usable.

## 3. The code

| Part | Where |
|---|---|
| Settings and their checks | `controller/config.h` (TurnConfig `heads`, `head_turns`, `head_agree`), `controller/config.cc` |
| File layout, scores, redraw, masks, agreement | `controller/turn.h` / `turn.cc`: `LoadTurnNet(..., heads)`, `TurnHeadScores`, `ActiveScores`, `RedrawHead`, `HeadedMasks`, `AgreeHeads` |
| The turn's choice and the log | `controller/plugin.cc` (step 4), `plugin.h` (`turn_head_`, `turn_head_rngs_`) |
| Heads, priors, export | `rl_agent/learner/turn_model.py` (`VdnNet(heads, prior_scale)`, `PriorNets`, `fold_prior`) |
| File encoding | `rl_agent/learner/turn_weights.py` (`heads`, `net_index`, `head_forward`) |
| Training | `rl_agent/learner/turn_trainer.py` (setting checks, start-line check), `level_bills.py` (`head_step`, coins) |
| Pipeline | `scripts/dbbench_pipeline/lib/plugin_config.py` (`head_keys`), `check_turn_run.py` (ARCH-6 per head, `heads` check) |

- **Weights file.** The magic number stays `RLTW0002`. A VDN file holds L0's net, then each deeper level's `H` nets
  in order, L1's first: `1 + (acting - 1) H` nets in all. Each head's prior is folded into its own plain net
  (hidden layers side by side, outputs summed), so the plugin never sees a prior. The file does not name `H`: the
  plugin takes it from its config and refuses any other net count, and the Python decoder infers it. With one
  head the file is the same as before, byte for byte.
- **Constraints.** `turn_heads` above 1 needs `turn_arch vdn`, `turn_acting >= 2`, `turn_periods`,
  `turn_l0_explore_own 1`, `turn_deep_explore_trained 0` and `turn_head_turns`. The trainer also needs
  `head_prior_scale`, a number >= 0. Only the level-bills trainer (`turn_periods`) trains heads.
- **New log fields.**
  - `turn_start`: `heads`, `head_turns`, `head_agree`.
  - `turn` lines: `head` (the active head per level; L0's is 0), `head_scores` (every head's four scores per
    level), `agree` (the share of heads agreeing with each deep move; -1 where the level holds) and
    `agree_blocked`.
  - Trainer `hold` lines: `boot` (the coins).
  - Trainer `levels` line: `heads` and `head_prior_scale`.
- **One head is unchanged.**
  - The trainer's weights and logs are byte-identical to commit `01cad9a` in 4 test configurations.
  - The plugin's decision logs are identical in 4 scenarios: factored; VDN with hold_ref; the deep arm's flags; the
    clock without `turn_deep_explore_trained`.
  - Only the wall-clock field `apply_us` and the temporary path differ.
- **Sizes.**
  - With `H = 8` and hidden width 32, each folded head is about 6,000 numbers, so one file is 1.17 MB.
    The archive of every version (one push every 5 turns) adds about 145 MB per 40M run.
  - The plugin scores every head every turn: about 150,000 multiply-adds.

## 4. Settings for the first batch

| Choice | Setting |
|---|---|
| Heads per deep level | `turn_heads` 8 |
| Turns between redraws (deep levels) | `turn_head_turns` 32 (8 decisions at the 4-turn clock) |
| L0 | not included: it keeps one net and its own coin |
| Agreement rule | its own arm; the other heads arm runs without it. q still to set (proposal: 0.5, a majority) |
| Leftover eps-greedy for the deep levels | none |
| Deep levels before their net has trained | act on their heads' priors from the first weights (`turn_deep_explore_trained` 0) |
| Body | one shared body per level, one output layer for its heads |
| Prior scale | `head_prior_scale` still to set, offline, from the size of the learned move values in the latest runs of the deep arm |
| Shared body for L1–L3 together (option A); held random tries (option B, Dabney et al. 2021) | not now: option A later, option B only if heads fail |

The base is the accepted deep arm, `bd`: lb15's `base.b15q4.json` plus `trainer.l0_deep_baseline_turns` 32. The
heads arm also sets `plugin.turn_heads` 8, `plugin.turn_head_turns` 32, `plugin.turn_deep_explore_trained` 0
and `trainer.head_prior_scale`.

## 5. Risks

- **Each head sees half the data.** A single head is therefore noisier than today's one net. The agreement arm
  tests whether that matters.
- **The prior sets the early behaviour.** With moves scored against hold, an untrained head prefers a move
  wherever one of its allowed moves has a prior value above hold's, whatever the scale.
  - Measured on 8 untrained heads at levels 1–3 with both deep moves allowed (2,000 random states): about two
    thirds of (state, head) pairs prefer a move.
  - Each head is mostly consistent: per head, the share runs from about 10% to 100%.
  - At scale 1 the median gap between a move and hold is 0.08–0.10 reward units.

  The scale sets only how long the prior outweighs the data. Too large, and the behaviour stays near-random but
  consistent for longer; too small, and the heads become alike.
- **Adam's momentum moves a head for a few steps after its last gradient.** This is standard for bootstrapped
  DQN: a head's gradient is zero on holds its coin did not choose.
- **Trainer time on CPU 8.** Each slow step runs every head in one pass. The preflight's smoke run measures it.

## 6. Test plan

1. **Suites.**
   - C++, local `controller/tests/run_local.sh`: the `TurnHeads` tests, the `TurnTest` heads tests, and
     `TurnGolden.HeadScoresMatchThePythonForwardPass`.
   - Python: `HeadsTest` in `test_turn_weights.py`, `test_turn_model.py` and `test_level_bills.py`;
     `test_plugin_config.py`; `test_check_turn_run.py`.
   - The node: the Debug tree and the preflight.
2. **A 1-hour live batch on the 8 machines.**
   - Arms: control `bd`, heads, and heads with the agreement rule.
   - Cells: W1/W2 × read/write × T2/T5/T9, l1 128, k4, 40M operations.
3. **What the report shows.**
   - Cost against the control per pair, in µs/op: a read table and a write table per workload.
   - How long settings last (`persistence.py`), and the share undone.
   - Whether different seeds end at the same settings.
   - The K paths.
