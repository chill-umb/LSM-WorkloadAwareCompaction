#include "plugin.h"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <limits>
#include <cstdio>
#include <exception>
#include <utility>

#include "learned2.h"
#include "policy.h"
#include "prior.h"

namespace rlc {

using ROCKSDB_NAMESPACE::RLHostOptions;
using ROCKSDB_NAMESPACE::RLJobRecord;
using ROCKSDB_NAMESPACE::RLLevelReadCounts;
using ROCKSDB_NAMESPACE::RLOpCounts;
using ROCKSDB_NAMESPACE::RLStepCounts;
using ROCKSDB_NAMESPACE::RLTreeSnapshot;

namespace {

constexpr auto kPoll = std::chrono::milliseconds(2);

uint64_t SteadyMicros() {
  return static_cast<uint64_t>(
      std::chrono::duration_cast<std::chrono::microseconds>(
          std::chrono::steady_clock::now().time_since_epoch())
          .count());
}

uint64_t Minus(uint64_t a, uint64_t b) { return a >= b ? a - b : 0; }

RLOpCounts Delta(const RLOpCounts& now, const RLOpCounts& before) {
  RLOpCounts d;
  d.keys_written = Minus(now.keys_written, before.keys_written);
  d.keys_read = Minus(now.keys_read, before.keys_read);
  d.seeks = Minus(now.seeks, before.seeks);
  d.bytes_written = Minus(now.bytes_written, before.bytes_written);
  return d;
}

std::vector<RLLevelReadCounts> Delta(
    const std::vector<RLLevelReadCounts>& now,
    const std::vector<RLLevelReadCounts>& before) {
  std::vector<RLLevelReadCounts> d(now.size());
  for (size_t i = 0; i < now.size() && i < before.size(); ++i) {
    d[i].probes = Minus(now[i].probes, before[i].probes);
    d[i].filter_passes = Minus(now[i].filter_passes, before[i].filter_passes);
    d[i].filter_hits = Minus(now[i].filter_hits, before[i].filter_hits);
    d[i].seeks = Minus(now[i].seeks, before[i].seeks);
    d[i].get_reopens = Minus(now[i].get_reopens, before[i].get_reopens);
    d[i].iter_reopens = Minus(now[i].iter_reopens, before[i].iter_reopens);
    d[i].reopen_nanos = Minus(now[i].reopen_nanos, before[i].reopen_nanos);
    d[i].hidden_steps = Minus(now[i].hidden_steps, before[i].hidden_steps);
  }
  return d;
}

RLStepCounts Delta(const RLStepCounts& now, const RLStepCounts& before) {
  RLStepCounts d;
  d.probes = Minus(now.probes, before.probes);
  d.block_probes = Minus(now.block_probes, before.block_probes);
  d.run_seeks = Minus(now.run_seeks, before.run_seeks);
  d.reopens = Minus(now.reopens, before.reopens);
  d.nexts_found = Minus(now.nexts_found, before.nexts_found);
  d.iter_skips = Minus(now.iter_skips, before.iter_skips);
  d.gets = Minus(now.gets, before.gets);
  d.scans = Minus(now.scans, before.scans);
  d.puts = Minus(now.puts, before.puts);
  return d;
}

// How far back a short job's window can start: n_win before its end, and a
// margin for the records' delay (they arrive within a poll).
uint64_t RingKeep(const Config& cfg) {
  return cfg.cost_model == 2 ? 4 * static_cast<uint64_t>(cfg.v2.n_win) : 0;
}

bool LearnerMode(const Config& cfg) {
  return cfg.mode == Mode::kPriorOnly || cfg.mode == Mode::kLearned;
}

// A level's divisor C_i (L0: C_0 = K0_cfg F, H §3).
double Divisor(const View& v, int level) {
  if (level == 0) return v.k0_cfg * v.F;
  return level < static_cast<int>(v.C.size()) ? v.C[level] : kNaN;
}

std::string CheckOptions(const RLHostOptions& o) {
  if (o.num_levels < 2) return "host: fewer than 2 levels";
  if (!(o.level_multiplier > 1)) {
    return "host: level multiplier T must exceed 1";
  }
  // The fork orders targets by T * additional[i]; the plugin's masks and
  // repair use T alone, so it runs only where the two agree.
  for (int additional : o.level_multiplier_additional) {
    if (additional != 1) {
      return "host: max_bytes_for_level_multiplier_additional must be all 1";
    }
  }
  if (o.base_level_bytes == 0) return "host: max_bytes_for_level_base is 0";
  if (o.write_buffer_size == 0) return "host: write_buffer_size is 0";
  return "";
}

// Bytes not being compacted per level, B_i.
std::vector<double> Held(const RLTreeSnapshot& snapshot, int n) {
  std::vector<double> held(n, 0);
  for (int i = 0; i < n && i < static_cast<int>(snapshot.levels.size()); ++i) {
    const auto& l = snapshot.levels[i];
    held[i] =
        static_cast<double>(l.bytes - std::min(l.bytes_compacting, l.bytes));
  }
  return held;
}

// The turn line's lists (log.h "turn").
std::string JsonMasks(const std::vector<TurnMask>& masks) {
  std::string out = "[";
  for (size_t i = 0; i < masks.size(); ++i) {
    out += i ? ",[" : "[";
    for (size_t a = 0; a < masks[i].size(); ++a) {
      out += (a ? "," : "") + std::string(masks[i][a] ? "1" : "0");
    }
    out += "]";
  }
  return out + "]";
}

std::string JsonActions(const std::vector<Action>& actions) {
  std::string out = "[";
  for (size_t i = 0; i < actions.size(); ++i) {
    out += (i ? "," : "") + JsonString(ActionName(actions[i]));
  }
  return out + "]";
}

// One action's four values as a JSON list (the L0 prior).
std::string JsonValues(const std::array<double, kNumActions>& values) {
  std::string out = "[";
  for (int a = 0; a < kNumActions; ++a) {
    out += (a ? "," : "") + JsonNumber(values[a]);
  }
  return out + "]";
}

std::string JsonScores(
    const std::vector<std::array<double, kNumActions>>& scores) {
  std::string out = "[";
  for (size_t i = 0; i < scores.size(); ++i) {
    out += i ? ",[" : "[";
    for (int a = 0; a < kNumActions; ++a) {
      out += (a ? "," : "") + JsonNumber(scores[i][a]);
    }
    out += "]";
  }
  return out + "]";
}

// Every head's scores per level (turn_heads): one JsonScores list per level.
std::string JsonHeadScores(const HeadScores& all) {
  std::string out = "[";
  for (size_t i = 0; i < all.size(); ++i) {
    out += (i ? "," : "") + JsonScores(all[i]);
  }
  return out + "]";
}

// The fork's eight per-level read counters by their log names, in
// RLLevelReadCounts' (and the host log's levels rows') order.
const std::pair<const char*, uint64_t RLLevelReadCounts::*> kReadCounters[] = {
    {"probes", &RLLevelReadCounts::probes},
    {"filter_passes", &RLLevelReadCounts::filter_passes},
    {"filter_hits", &RLLevelReadCounts::filter_hits},
    {"seeks", &RLLevelReadCounts::seeks},
    {"get_reopens", &RLLevelReadCounts::get_reopens},
    {"iter_reopens", &RLLevelReadCounts::iter_reopens},
    {"reopen_nanos", &RLLevelReadCounts::reopen_nanos},
    {"hidden_steps", &RLLevelReadCounts::hidden_steps}};

// L0's raw read counts over one turn (turn_l0_bill; log.h "turn"), from the
// per-level counter differences `d`: the fork's eight counters at L0, and
// L1's hidden steps, which the scan rule charges to L0 as attribution.cc
// does. Unpriced: the trainer prices them.
std::string JsonL0Read(const std::vector<RLLevelReadCounts>& d) {
  const RLLevelReadCounts l0 = d.empty() ? RLLevelReadCounts() : d[0];
  const uint64_t l1_hidden = d.size() > 1 ? d[1].hidden_steps : 0;
  std::string out = "{";
  for (const auto& c : kReadCounters) {
    out += (out.size() > 1 ? ",\"" : "\"") + std::string(c.first) +
           "\":" + std::to_string(l0.*c.second);
  }
  return out + ",\"l1_hidden_steps\":" + std::to_string(l1_hidden) + "}";
}

// Every level's raw read counts over one window (level_reads; log.h "turn"
// and "level_reads"), from the per-level counter differences `d`: one list
// per counter, one whole number per level, each counted at the level where
// the read happened (hidden steps too: unshifted). Unpriced.
std::string JsonLevelReads(const std::vector<RLLevelReadCounts>& d) {
  std::string out = "{";
  for (const auto& c : kReadCounters) {
    out += (out.size() > 1 ? ",\"" : "\"") + std::string(c.first) + "\":[";
    for (size_t i = 0; i < d.size(); ++i) {
      out += (i ? "," : "") + std::to_string(d[i].*c.second);
    }
    out += "]";
  }
  return out + "}";
}

std::string JsonBools(const std::vector<bool>& values) {
  std::string out = "[";
  for (size_t i = 0; i < values.size(); ++i) {
    out += (i ? "," : "") + std::string(values[i] ? "1" : "0");
  }
  return out + "]";
}

std::string JsonSlowX(
    const std::vector<std::array<double, kNumSlowFeatures>>& sx) {
  std::string out = "[";
  for (size_t i = 0; i < sx.size(); ++i) {
    out += i ? ",[" : "[";
    for (int f = 0; f < kNumSlowFeatures; ++f) {
      out += (f ? "," : "") + JsonNumber(sx[i][f]);
    }
    out += "]";
  }
  return out + "]";
}

std::string JsonRungMasks(const std::vector<std::vector<bool>>& rm) {
  std::string out = "[";
  for (size_t i = 0; i < rm.size(); ++i) {
    out += (i ? "," : "") + JsonBools(rm[i]);
  }
  return out + "]";
}

std::string JsonRungScores(const std::vector<std::vector<double>>& rs) {
  std::string out = "[";
  for (size_t i = 0; i < rs.size(); ++i) {
    out += i ? ",[" : "[";
    for (size_t r = 0; r < rs[i].size(); ++r) {
      out += (r ? "," : "") + JsonNumber(rs[i][r]);
    }
    out += "]";
  }
  return out + "]";
}

std::string JsonInts(const std::vector<int>& values) {
  std::string out = "[";
  for (size_t i = 0; i < values.size(); ++i) {
    out += (i ? "," : "") + std::to_string(values[i]);
  }
  return out + "]";
}

double At(const std::vector<double>& v, int i) {
  return i >= 0 && i < static_cast<int>(v.size()) ? v[i] : 0.0;
}

// The oldest due-since among due levels; 0 if none is due.
uint64_t OldestDueSince(const RLTreeSnapshot& snapshot) {
  uint64_t oldest = 0;
  for (const auto& l : snapshot.levels) {
    if (l.due_since_micros > 0 &&
        (oldest == 0 || l.due_since_micros < oldest)) {
      oldest = l.due_since_micros;
    }
  }
  return oldest;
}

}  // namespace

Controller::Controller(RLControllerHost* host, const std::string& config_path,
                       std::function<uint64_t()> clock)
    : host_(host), now_(clock ? std::move(clock) : SteadyMicros) {
  options_ = host_->Options();
  n_ = std::max(options_.num_levels, 1);
  std::string error;
  bool ok = LoadConfig(config_path, &cfg_, &error);
  const bool parsed = ok;
  // The input set every learned2 feature vector and weights check follows
  // (learned2.h), before any weights are read.
  SetF2Inputs(ok ? cfg_.f2_inputs : 1);
  if (ok) {
    error = CheckOptions(options_);
    ok = error.empty();
  }
  ok = ok && CheckConfigAgainstHost(cfg_, options_.l0_trigger,
                                    options_.l0_slowdown_trigger, &error);
  if (ok && cfg_.mode == Mode::kTurn) {
    std::string why;
    if (cfg_.turn.acting > n_) {
      error = "config: turn_acting exceeds the host's " + std::to_string(n_) +
              " levels";
      ok = false;
    } else if (!MakeLadder(cfg_.turn.k_rungs, options_.l0_trigger,
                           &turn_k_ladder_, &why) ||
               !MakeLadder(cfg_.turn.m_rungs, 1.0, &turn_m_ladder_, &why)) {
      error = "config: " + why;
      ok = false;
    }
  }
  for (const ScheduledChange& change : cfg_.schedule) {
    if (ok && change.m.size() != static_cast<size_t>(n_)) {
      error = "config: apply_m needs one value per level (" +
              std::to_string(n_) + ")";
      ok = false;
    }
  }
  // The logs the config names are opened even when a later value was
  // invalid, so the fallback is logged where the run looks for it.
  for (auto* log : {&decisions_, &transitions_}) {
    const std::string& path =
        log == &decisions_ ? cfg_.decision_log : cfg_.transition_log;
    std::string log_error;
    if (!path.empty() && !log->Open(path, &log_error)) {
      if (ok) error = "log: " + log_error;
      ok = false;
    }
  }

  const RLOpCounts ops = host_->OpCounts();
  std::vector<RLLevelReadCounts> reads;
  host_->ReadCounters(&reads);
  reads.resize(n_);
  const RLStepCounts steps = host_->StepCounts();
  prev_steps_ = steps;
  ring_.Reset({StepOps(steps), steps});
  decision_ops_.assign(n_, {});
  rng_.seed(static_cast<uint64_t>(cfg_.seed));
  // A second stream from the same seed (turn_l0_explore_own); unused otherwise.
  turn_deep_rng_.seed(static_cast<uint64_t>(cfg_.seed) * 0x9E3779B97F4A7C15ULL +
                      0xD1B54A32D192ED03ULL);
  // The head draws (turn_heads): a stream of each level's own from the seed.
  turn_head_.assign(n_, -1);
  turn_head_rngs_.clear();
  for (int i = 0; i < n_; ++i) {
    std::seed_seq seq{static_cast<uint64_t>(cfg_.seed), uint64_t{0x68656164},
                      static_cast<uint64_t>(i)};
    turn_head_rngs_.emplace_back(seq);
  }
  last_snapshot_ = host_->Snapshot();
  stats_.Reset(n_, ops, reads);
  clock_.Add(now_(), ops.total());
  prev_ops_ = ops;
  prev_reads_ = reads;
  parts_.assign(n_, LevelParts());
  intervals_.assign(n_, Interval());
  for (Interval& interval : intervals_) interval.start_op = ops.total();
  last_decision_op_.assign(n_, ops.total());
  prev_held_.assign(n_, 0);
  f2_.assign(n_, F2Agent());
  for (F2Agent& a : f2_) a.decision_op = ops.total();
  // Turn mode: native anchors, the first turn open from here.
  turn_anchors_.assign(n_, AnchorState());
  turn_defer_.assign(n_, TurnDefer());
  turn_act_.inflow.assign(n_, 0.0);
  turn_act_.probes.assign(n_, 0.0);
  for (auto* f : {&turn_act_.hit_reads, &turn_act_.fp_reads, &turn_act_.seeks,
                  &turn_act_.get_reopens, &turn_act_.iter_reopens}) {
    f->assign(n_, 0.0);
  }
  turn_op0_ = turn_start_op_ = ops.total();
  turn_next_op_ =
      turn_start_op_ + static_cast<uint64_t>(std::max(1.0, cfg_.turn.turn_ops));
  turn_ops0_ = ops;
  turn_reads0_ = reads;
  // Hold-only's read windows (level_reads), the first open from here: only
  // from a config that parsed, so the window length is its own.
  lr_windows_ = parsed && cfg_.level_reads && cfg_.mode == Mode::kHoldOnly &&
                cfg_.level_reads_ops > 0;
  lr_op0_ = ops.total();
  lr_next_op_ = lr_op0_ + cfg_.level_reads_ops;
  lr_reads0_ = reads;

  // Start from the values in effect, so the first Apply is not a jump.
  m_applied_.assign(n_, 1.0);
  k0_applied_ = options_.l0_trigger;
  if (last_snapshot_) {
    if (last_snapshot_->level_target_multipliers.size() ==
        static_cast<size_t>(n_)) {
      m_applied_ = last_snapshot_->level_target_multipliers;
    }
    if (last_snapshot_->l0_trigger > 0) {
      k0_applied_ = last_snapshot_->l0_trigger;
    }
    prev_running_ = last_snapshot_->running_start_level;
    if (!last_snapshot_->levels.empty()) {
      prev_l0_due_ = last_snapshot_->levels[0].score >= 1;
      prev_k0_all_ = last_snapshot_->levels[0].num_files;
    }
    prev_held_ = Held(*last_snapshot_, n_);
  }
  m_target_ = m_applied_;
  k0_target_ = k0_applied_;
  controls_.assign(n_, LevelControl());
  for (int i = 1; i < n_; ++i) controls_[i].timing = m_applied_[i];
  l0_.anchor = options_.l0_trigger;
  l0_.offset = k0_applied_ - options_.l0_trigger;

  const Bounds& b = cfg_.bounds;
  decisions_.Write(
      JsonLine("start")
          .Str("mode", cfg_.mode_name)
          .Uint("op", ops.total())
          .Uint("t_us", now_())
          .Uint("num_levels", static_cast<uint64_t>(n_))
          .Num("m_min", b.m_min)
          .Num("m_max", b.m_max)
          .Num("k0_min", b.k0_min)
          .Num("k0_cap", b.k0_cap)
          .Num("epsilon", b.epsilon)
          .Num("phi_min", b.phi_min)
          .Num("alpha", b.alpha)
          .Num("kappa_d", b.kappa_d)
          .Num("kappa_a", b.kappa_a)
          .Num("k", cfg_.k)
          .Num("setoptions_min_interval_ms", cfg_.setoptions_min_interval_ms)
          .Num("cost_model", cfg_.cost_model)
          .Num("explore", cfg_.explore)
          .Num("seed", cfg_.seed)
          .Str("weights_path", cfg_.weights_path)
          .Nums("m", m_applied_)
          .Num("k0", k0_applied_)
          .str());
  if (cfg_.mode == Mode::kTurn) {
    const TurnConfig& t = cfg_.turn;
    std::string names = "[";
    const std::vector<std::string> features = TurnFeatureNames(t.acting);
    for (size_t i = 0; i < features.size(); ++i) {
      names += (i ? "," : "") + JsonString(features[i]);
    }
    JsonLine start("turn_start");
    start.Uint("op", ops.total())
        .Uint("t_us", now_())
        .Num("turn_ops", t.turn_ops)
        .Num("acting", t.acting)
        .Str("arch", t.arch == 1 ? "vdn" : "factored")
        .Num("kappa", t.kappa)
        .Num("decay", t.decay ? 1 : 0)
        .Num("margin", t.margin)
        .Num("sigma_max", t.sigma_max)
        .Num("glide_share", t.glide_share)
        .Num("forecast_turns", t.forecast_turns)
        .Num("guard_owed_bytes", t.guard_owed_bytes)
        .Num("guard_l0_flushes", t.guard_l0_flushes)
        .Num("safety_l0_flushes", t.safety_l0_flushes)
        .Num("safety_pending_bytes", t.safety_pending_bytes)
        .Num("k_defer_max", t.k_defer_max)
        .Num("renew_band", t.renew_band)
        .Num("max_topups", t.max_topups)
        .Num("explore_start", t.explore_start)
        .Num("explore_end", t.explore_end)
        .Num("explore_turns", t.explore_turns)
        .Nums("k_rungs", t.k_rungs)
        .Nums("m_rungs", t.m_rungs)
        .Num("k_cfg", options_.l0_trigger)
        .Nums("periods", std::vector<double>(t.periods.begin(),
                                             t.periods.end()))
        .Num("slow_explore_decisions",
             t.slow_explore_decisions)
        .Num("compact_step", t.compact_step ? 1 : 0)
        .Num("guard_added", t.guard_added ? 1 : 0)
        .Num("l0_explore_own", t.l0_explore_own ? 1 : 0)
        .Num("deep_explore_trained",
             t.deep_explore_trained ? 1 : 0)
        .Num("hold_ref", t.hold_ref ? 1 : 0)
        .Raw("features", names + "]");
    if (t.heads > 1) {
      start.Num("heads", t.heads)
          .Num("head_turns", t.head_turns)
          .Num("head_agree", t.head_agree);
    }
    if (t.deep_clean_masks) {
      start.Num("deep_clean_masks", 1);
    }
    if (t.target_rungs) {
      start.Num("target_rungs", 1)
          .Num("deep_switch_margin", t.deep_switch_margin);
    }
    if (t.l0_target_rungs) {
      start.Num("l0_target_rungs", 1)
          .Num("l0_switch_margin", t.l0_switch_margin);
    }
    decisions_.Write(start.str());
  }
  // One line per scheduled change; a schedule of several also numbers them.
  for (size_t i = 0; i < cfg_.schedule.size(); ++i) {
    const ScheduledChange& change = cfg_.schedule[i];
    JsonLine line("apply_scheduled");
    line.Uint("op", ops.total())
        .Uint("t_us", now_())
        .Uint("apply_at_op", change.at_op)
        .Nums("m", change.m)
        .Num("k0", change.k0);
    if (cfg_.schedule.size() > 1) line.Uint("index", i);
    decisions_.Write(line.str());
  }
  if (!ok) EnterFallback(error);
  // Runs on RocksDB's threads: nothing may escape into the host. A record
  // that cannot be queued (out of memory) is counted, and the next poll falls
  // back, since the attribution would then be incomplete.
  host_->SetJobCallback([this](const RLJobRecord& job) noexcept {
    try {
      std::lock_guard<std::mutex> lock(queue_mu_);
      queue_.push_back(job);
    } catch (...) {
      lost_jobs_.store(true, std::memory_order_relaxed);
    }
  });
}

Controller::~Controller() { Stop(); }

void Controller::Start() {
  thread_ = std::thread([this] { Run(); });
}

void Controller::Run() noexcept {
  // Step() catches everything it can; this is the last line of defence, so
  // nothing reaches std::terminate inside the host process.
  try {
    std::unique_lock<std::mutex> lock(stop_mu_);
    while (!stop_) {
      lock.unlock();
      Step();
      lock.lock();
      stop_cv_.wait_for(lock, kPoll, [this] { return stop_; });
    }
  } catch (...) {
    fprintf(stderr, "rl_controller: the polling thread stopped on an error\n");
  }
}

void Controller::Step() noexcept {
  try {
    Poll(true);
  } catch (const std::exception& e) {
    FallbackNoThrow(std::string("plugin error: ") + e.what());
  } catch (...) {
    FallbackNoThrow("plugin error");
  }
}

void Controller::Poll(bool decide) {
  const uint64_t now = now_();
  const RLOpCounts ops = host_->OpCounts();
  std::vector<RLLevelReadCounts> reads;
  host_->ReadCounters(&reads);
  reads.resize(n_);
  const RLStepCounts steps = host_->StepCounts();
  const std::shared_ptr<const RLTreeSnapshot> snapshot = host_->Snapshot();
  // The previous snapshot's due levels still count when trimming the op
  // clock: a job's begin record can arrive after the snapshot in which its
  // level stopped being due.
  const uint64_t previous_due =
      last_snapshot_ ? OldestDueSince(*last_snapshot_) : 0;
  if (snapshot) last_snapshot_ = snapshot;
  clock_.Add(now, ops.total());

  // The segment since the last poll, under the state sampled then.
  Segment segment;
  segment.ops = Delta(ops, prev_ops_);
  segment.reads = Delta(reads, prev_reads_);
  segment.slot_level = prev_running_;
  segment.l0_due = prev_l0_due_;
  segment.k0 = prev_k0_all_;
  segment.K0 = k0_applied_;
  segment.held = prev_held_;
  segment.steps = Delta(steps, prev_steps_);
  AttributeSegment(segment, &parts_);
  prev_ops_ = ops;
  prev_reads_ = reads;
  prev_steps_ = steps;

  std::vector<RLJobRecord> jobs;
  {
    std::lock_guard<std::mutex> lock(queue_mu_);
    jobs.swap(queue_);
  }
  if (lost_jobs_.exchange(false, std::memory_order_relaxed)) {
    EnterFallback("a job record was lost in the job callback");
  }
  // The windows use the poll samples only, as the evaluator uses the host
  // log's periodic snap records only (cost_model_v2.window).
  for (const RLJobRecord& job : jobs) {
    if (cfg_.cost_model == 2) RecordJob(job);
    if (cfg_.mode == Mode::kTurn) TurnJob(job);
    stats_.OnJob(job, clock_, &parts_);
    if (job.kind == RLJobRecord::Kind::kCompactionEnd && job.start_level == 0 &&
        !job.trivial && job.ok) {
      ++f2_l0_merges_;
    }
    if (cfg_.mode == Mode::kLearned2) {
      // Input set 2's activity of the open window (learned2.h F2State): the
      // host log writes an h record, with its write-stall flags, after every
      // flush and compaction; the plugin reads the flags at this poll.
      if (job.kind == RLJobRecord::Kind::kCompactionEnd ||
          job.kind == RLJobRecord::Kind::kFlushEnd) {
        f2_act_.ends += 1;
        if (last_snapshot_ && (last_snapshot_->write_stopped ||
                               last_snapshot_->write_delayed)) {
          f2_act_.stall_ends += 1;
        }
      }
      if (job.kind == RLJobRecord::Kind::kCompactionEnd && job.ok &&
          !job.trivial && job.start_level >= 1) {
        f2_act_.deep_bytes += static_cast<double>(job.s) +
                              static_cast<double>(job.o);
      }
    }
  }
  if (cfg_.cost_model == 2) ring_.Add({StepOps(steps), steps}, RingKeep(cfg_));
  // Trim only after this poll's records have read their waits (G §3), and
  // keep samples back to the oldest due-since either snapshot shows.
  const uint64_t current_due =
      last_snapshot_ ? OldestDueSince(*last_snapshot_) : 0;
  clock_.Trim(now, previous_due == 0  ? current_due
                   : current_due == 0 ? previous_due
                                      : std::min(previous_due, current_due));
  if (!flush_size_logged_ && stats_.flush_file_bytes > 0) {
    flush_size_logged_ = true;
    decisions_.Write(
        JsonLine("flush_size")
            .Uint("op", ops.total())
            .Uint("t_us", now)
            .Num("F", stats_.flush_file_bytes)
            .Num("C_0", options_.l0_trigger * stats_.flush_file_bytes)
            .str());
  }

  prev_running_ = stats_.RunningLevel(
      last_snapshot_ ? last_snapshot_->running_start_level : -1);
  if (last_snapshot_) {
    if (!last_snapshot_->levels.empty()) {
      prev_l0_due_ = last_snapshot_->levels[0].score >= 1;
      prev_k0_all_ = last_snapshot_->levels[0].num_files;
    }
    prev_held_ = Held(*last_snapshot_, n_);
  }
  if (cfg_.mode == Mode::kTurn) {
    // The open turn's share of polls with a merge running and with writes
    // slowed or stopped (the state's busy_share and stall_share).
    turn_act_.polls += 1;
    if (prev_running_ >= 0) turn_act_.busy_polls += 1;
    if (last_snapshot_ &&
        (last_snapshot_->write_stopped || last_snapshot_->write_delayed)) {
      turn_act_.stall_polls += 1;
    }
  }

  if (!draining_ && host_->Draining()) EnterDrain(ops, reads, now);
  // Hold-only's read windows (level_reads): the first poll past a boundary
  // closes the window, as a turn closes; through a fallback too.
  if (lr_windows_ && !draining_ && ops.total() >= lr_next_op_) {
    LevelReadsWindow(ops.total(), reads, now, /*final=*/false);
  }
  if (next_scheduled_ < cfg_.schedule.size() && !fallback_ && !draining_ &&
      ops.total() >= cfg_.schedule[next_scheduled_].at_op) {
    ApplyScheduled(ops.total(), now);
  }
  f2_boundary_ = false;
  if (cfg_.mode == Mode::kLearned2) F2Window(ops, now);
  if (decide && !fallback_ && !draining_ &&
      (cfg_.mode == Mode::kLearned || cfg_.mode == Mode::kLearned2)) {
    PollWeights(ops.total(), now);
  }
  if (decide && !fallback_ && !draining_ && last_snapshot_ &&
      cfg_.mode == Mode::kTurn) {
    // Turns close during a write stop too: the operation clock decides.
    std::string error;
    if (!TurnPoll(*last_snapshot_, ops, reads, now, &error)) {
      if (host_->Draining()) {
        EnterDrain(ops, reads, now);
      } else {
        EnterFallback("Apply failed: " + error);
      }
    }
  } else if (decide && !fallback_ && !draining_ && last_snapshot_) {
    std::vector<DecisionRecord> made;
    if (!last_snapshot_->write_stopped) {
      made = Decide(*last_snapshot_, ops, reads, steps, now);
    }
    std::string error;
    const bool ok = Flush(ops.total(), now, !made.empty(), &error);
    for (DecisionRecord& r : made) {
      r.effective = r.level == 0 ? k0_applied_ : m_applied_[r.level];
      decisions_.Write(DecisionLine(r));
    }
    if (!ok) {
      if (host_->Draining()) {
        EnterDrain(ops, reads, now);
      } else {
        EnterFallback("Apply failed: " + error);
      }
    }
  }
  CheckLogs();
}

void Controller::EnterDrain(const RLOpCounts& ops,
                            const std::vector<RLLevelReadCounts>& reads,
                            uint64_t now) {
  draining_ = true;
  decisions_.Write(
      JsonLine("drain").Uint("op", ops.total()).Uint("t_us", now).str());
  // Hold-only's last read window, however short: the lines end at the drain.
  if (lr_windows_) LevelReadsWindow(ops.total(), reads, now, /*final=*/true);
  Invalidate("drain");
  // The last turn's line: the state where the run's turns end.
  if (cfg_.mode == Mode::kTurn && !fallback_ && !turn_final_written_ &&
      last_snapshot_) {
    turn_final_written_ = true;
    std::string error;
    TurnBoundary(*last_snapshot_, ops, reads, now, /*final=*/true, &error);
  }
}

std::vector<DecisionRecord> Controller::Decide(
    const RLTreeSnapshot& snapshot, const RLOpCounts& ops,
    const std::vector<RLLevelReadCounts>& reads, const RLStepCounts& steps,
    uint64_t now) {
  if (cfg_.mode == Mode::kLearned2) {
    return DecideLearned2(snapshot, ops, reads, now);
  }
  const Bounds& b = cfg_.bounds;
  const bool hold_only = cfg_.mode == Mode::kHoldOnly;
  const bool learner = LearnerMode(cfg_);
  // The controller's own values: they reach RocksDB at the next Apply.
  View v =
      MakeView(options_, snapshot, stats_, ops, reads, m_target_, k0_target_);
  FillCostModel2(&v, stats_, steps, cfg_);
  // A-Impl-6's live cap bounds the L0 agent's actions; hold-only keeps the
  // configured bound, so its log reads the trigger it really holds.
  if (!hold_only && n_ > 1) v.k0_live_cap = LiveK0Cap(v.C[1], v.F);
  const Bounds b0 = L0Bounds(b, v.k0_live_cap);
  const uint64_t op = ops.total();
  std::vector<double> m = m_target_;
  std::vector<DecisionRecord> made;
  // Top-down, so each level's mask sees the decisions above it.
  for (int level = 0; level <= v.last && level < n_; ++level) {
    const double N = v.N[level];
    const double since =
        static_cast<double>(Minus(op, last_decision_op_[level]));
    // G-iv: N_j / k operations per decision, except L0, whose state changes
    // only at flushes and L0 compactions: it decides once per flush,
    // N_0 / K0_cfg operations.
    const double per_turnover = level == 0 ? v.k0_cfg : cfg_.k;
    if (!(N > 0) || !(per_turnover > 0) || since < N / per_turnover) continue;
    // Hold-only does not relax either: it never changes a value.
    const double turnovers = hold_only ? 0 : since / N;
    DecisionRecord r;
    r.id = next_id_++;
    r.level = level;
    r.op = op;
    r.t_us = now;
    r.mode = cfg_.mode_name;
    std::vector<double> state;
    Choice choice;
    Opening next;
    // The learner modes: Q per action and the draws, two per decision so
    // the generator's stream does not depend on which branch is taken.
    const auto learn = [&](Agent agent) {
      std::uniform_real_distribution<double> unit(0.0, 1.0);
      const double u_explore = unit(rng_);
      const double u_pick = unit(rng_);
      Values q{};
      const char* tag = "prior";
      const Model* model = nullptr;
      if (cfg_.mode == Mode::kLearned) {
        model = weights_.Find(agent, level);
        tag = model != nullptr ? "learned" : "cold";
      }
      std::array<double, kNumActions> f{};
      if (model != nullptr) f = Forward(*model, state);
      for (int a = 0; a < kNumActions; ++a) q[a] = -r.b[a] + f[a];
      r.q.assign(q.begin(), q.end());
      r.weights = model != nullptr ? weights_.version : 0;
      return DecideLearner(q, r.mask, cfg_.explore, u_explore, u_pick, tag);
    };
    if (level == 0) {
      const L0Control c = RelaxL0(l0_, turnovers, options_.l0_trigger, b0);
      v.K0 = c.K0(b0);
      r.agent = Agent::kL0;
      r.mask = L0Mask(c, v.k0, v.K0, b0);
      r.b = L0Prior(v, c, cfg_);
      state = L0Features(v, c, parts_[0], cfg_);
      choice = learner ? learn(Agent::kL0)
                       : DecideL0(cfg_, v, c, r.mask, parts_[0]);
      next.value_before = v.K0;
      l0_ = ActL0(c, choice.action, v.k0, b0);
      r.old_value = k0_applied_;
      r.requested = l0_.K0(b0);
      r.anchor = l0_.anchor;
      r.timing = l0_.offset;
      v.K0 = l0_.K0(b0);  // the levels below see the new trigger
    } else {
      const bool last = level == v.last;
      const LevelControl c = Relax(controls_[level], turnovers, b);
      m[level] = c.m();
      r.agent = last ? Agent::kLast : Agent::kInterior;
      r.mask = LevelMask(m, level, last, c, v.phi[level], v.T, b);
      r.b = LevelPrior(v, level, c, cfg_);
      state = LevelFeatures(v, level, last, c, parts_[level],
                            stats_.levels[level].wait_carry, cfg_);
      choice = learner ? learn(r.agent)
                       : DecideLevel(cfg_, v, level, last, r.mask);
      next.value_before = c.m();
      controls_[level] = Act(c, choice.action, v.phi[level], b);
      m[level] = controls_[level].m();
      r.old_value = m_applied_[level];
      r.requested = m[level];
      r.anchor = controls_[level].anchor;
      r.timing = controls_[level].timing;
    }
    r.action = choice.action;
    r.reason = choice.reason;
    // G §3: the mean wait per release, carried forward from the last
    // interval with a release (waits are attributed when a job ends).
    const LevelParts& closing = parts_[level];
    if (closing.waits > 0) {
      stats_.levels[level].wait_carry = closing.wait_ops / closing.waits;
    }
    next.agent = r.agent;
    next.state = state;
    next.mask = r.mask;
    next.b = r.b;
    next.id = r.id;
    next.has_action = true;
    next.action = choice.action;
    next.value_after = r.requested;
    if (learner) {
      // H §3's neighbour charge reads the neighbours as they are now, the
      // levels above with this poll's decisions applied.
      if (level >= 1) next.up = Neighbour(v, level - 1, m);
      if (level + 1 <= v.last && level + 1 < n_) {
        next.down = Neighbour(v, level + 1, m);
      }
    }
    CloseInterval(level, v, next, op);
    last_decision_op_[level] = op;
    std::deque<uint64_t>& points = decision_ops_[level];
    points.push_back(op);
    while (points.size() > 256) points.pop_front();
    made.push_back(r);
  }
  // Hold-only never repairs and never applies: it is native RocksDB under
  // whatever values it started with (ARCH-5), even ones its bounds refuse.
  if (made.empty() || hold_only) return made;

  const std::vector<double> before = m;
  for (int level : Repair(&m, v.T, b)) {
    controls_[level].timing = m[level] / controls_[level].anchor;
    decisions_.Write(JsonLine("repair")
                         .Uint("level", static_cast<uint64_t>(level))
                         .Uint("op", op)
                         .Num("old", before[level])
                         .Num("new", m[level])
                         .Str("reason", "targets must not shrink going down")
                         .str());
  }
  m_target_ = m;
  k0_target_ = l0_.K0(b0);
  if (m_target_ != m_applied_ || k0_target_ != k0_applied_) {
    if (pending_first_id_ == 0) pending_first_id_ = made.front().id;
    last_id_ = made.back().id;
  }
  return made;
}

double Controller::F2Inflow(int agent) const {
  const int j = std::max(agent, 1);
  return j < n_ && j < static_cast<int>(stats_.levels.size())
             ? stats_.levels[j].inflow_bytes
             : 0;
}

bool Controller::F2Settled(int agent) const {
  const F2Agent& a = f2_[agent];
  // A trial's switches are measured at once: alternation, not settling,
  // cancels the slow drift (the noise fix, config.h).
  if (agent == 0 && cfg_.k_trials) return true;
  if (!a.changed_once) return true;
  const int j = std::max(agent, 1);
  if (j >= static_cast<int>(f2_C_.size()) ||
      j >= static_cast<int>(m_target_.size())) {
    return false;
  }
  const double cap = f2_C_[j] * m_target_[j];
  return cap > 0 &&
         F2Inflow(agent) - a.inflow_at_change >= cfg_.settle_turnovers * cap;
}

void Controller::F2Changed(int agent, uint64_t op) {
  F2Agent& a = f2_[agent];
  a.changed_once = true;
  a.change_op = op;
  a.inflow_at_change = F2Inflow(agent);
  // With cycle windows a change comes at a boundary, at the open window's
  // first operation: the whole window runs under the new setting.
  if (!(cfg_.window_cycles > 0 && f2_boundary_ && op == f2_window_op_)) {
    f2_window_changed_ = true;
  }
  if (agent < static_cast<int>(f2_window_settled_.size()) && !F2Settled(agent)) {
    f2_window_settled_[agent] = 0;
  }
}

bool Controller::F2TrialStep(int* K, int k_min, int k_cap, uint64_t op,
                             std::string* reason, F2TrialNote* note) {
  F2Trial& t = f2_trial_;
  const auto allowed = [&](int k) { return k >= k_min && k <= k_cap; };
  const auto fill = [&]() {
    note->inc = t.inc;
    note->cand = t.cand;
    note->blocks = t.blocks;
    note->number = t.number;
  };
  if (!t.active) {
    if (op < t.wait_until) return false;
    const int k = *K;
    // The direction: on after an adoption; else the other way from the
    // last trial; up first when nothing says otherwise. Never one that
    // failed since the last adoption, never out of bounds.
    std::vector<int> dirs;
    if (t.last_adopted && t.last_dir != 0) dirs.push_back(t.last_dir);
    if (t.last_dir != 0) dirs.push_back(-t.last_dir);
    dirs.push_back(+1);
    dirs.push_back(-1);
    int dir = 0;
    for (int d : dirs) {
      const int bit = d > 0 ? 2 : 1;
      if ((t.failed & bit) == 0 && allowed(k + d)) {
        dir = d;
        break;
      }
    }
    if (dir == 0) {
      // Both neighbours failed (or lie out of bounds): rest, then again.
      t.failed = 0;
      t.last_adopted = false;
      t.wait_until = op + static_cast<uint64_t>(cfg_.trial_rest_ops);
      return false;
    }
    t.active = true;
    t.inc = k;
    t.cand = k + dir;
    t.blocks = 0;
    t.on_cand = true;
    t.block_op = op;
    t.last_dir = dir;
    ++t.number;
    *K = t.cand;
    *reason = "trial";
    fill();
    return true;
  }
  if (static_cast<double>(Minus(op, t.block_op)) < cfg_.trial_block_ops) {
    return false;
  }
  ++t.blocks;
  if (t.blocks >= cfg_.trial_min_blocks) {
    const std::vector<const Model*> models = weights_.FindAll(Agent::kF, 0);
    if (!models.empty() && !f2_recent_x_.empty()) {
      const std::vector<std::vector<double>> xs(f2_recent_x_.begin(),
                                                f2_recent_x_.end());
      note->verdict = F2TrialVerdict(
          models, xs, kF2LogK, std::log2(static_cast<double>(t.inc)),
          std::log2(static_cast<double>(t.cand)), cfg_.vote_share,
          cfg_.min_effect);
      note->judged = true;
    }
  }
  const int verdict = note->judged ? note->verdict.verdict : 0;
  const int bit = t.last_dir > 0 ? 2 : 1;
  const auto end = [&](bool adopt) {
    t.active = false;
    t.last_adopted = adopt;
    if (adopt) {
      t.failed = 0;
    } else {
      t.failed |= bit;
    }
    // One block at the incumbent before the next trial.
    t.wait_until = op + static_cast<uint64_t>(cfg_.trial_block_ops);
  };
  fill();
  if (verdict != 0 || t.blocks >= cfg_.trial_max_blocks) {
    const bool adopt = verdict > 0;
    end(adopt);
    *K = adopt ? t.cand : t.inc;
    *reason = adopt ? "adopt" : verdict < 0 ? "reject" : "inconclusive";
    if (!allowed(*K)) {
      *K = t.on_cand ? t.cand : t.inc;
      *reason = "abandon";
    }
    return true;
  }
  const int next = t.on_cand ? t.inc : t.cand;
  if (!allowed(next)) {
    // The bounds moved under the trial: give it up where it stands.
    end(false);
    *K = t.on_cand ? t.cand : t.inc;
    *reason = "abandon";
    return true;
  }
  t.on_cand = !t.on_cand;
  t.block_op = op;
  *K = next;
  *reason = t.on_cand ? "trial" : "back";
  return true;
}

void Controller::F2Window(const RLOpCounts& ops, uint64_t now) {
  const uint64_t op = ops.total();
  const auto open_window = [&]() {
    f2_window_open_ = true;
    f2_window_op_ = op;
    f2_window_ops_ = ops;
    f2_window_changed_ = false;
    f2_l0_merges_ = 0;
    f2_window_settled_.assign(n_, 0);
    for (int i = 0; i < n_; ++i) f2_window_settled_[i] = F2Settled(i) ? 1 : 0;
    // Input set 2: the new window's start, before this poll's decision (so
    // f2_k_prev_ is the K of the window that just closed).
    f2_act_ = F2Activity();
    f2_window_steps_ = prev_steps_;
    f2_k_prev_ = k0_applied_;
    f2_start_pending_ = 0;
    f2_start_l0_files_ = 0;
    f2_start_deep_max_ = 0;
    if (last_snapshot_) {
      f2_start_pending_ =
          static_cast<double>(last_snapshot_->pending_compaction_bytes);
      const auto& levels = last_snapshot_->levels;
      if (!levels.empty()) f2_start_l0_files_ = levels[0].num_files;
      for (size_t i = 1; i + 1 < levels.size(); ++i) {
        f2_start_deep_max_ = std::max(f2_start_deep_max_, levels[i].score);
      }
    }
  };
  if (!f2_window_open_) {
    f2_prev_act_ = F2Activity();
    open_window();
    return;
  }
  const double length = static_cast<double>(Minus(op, f2_window_op_));
  // Cycle windows (config.h window_cycles): close after the L0 merges, or
  // at window_ops if they do not come; else every window_ops.
  const bool cycles_done =
      cfg_.window_cycles > 0 &&
      f2_l0_merges_ >= static_cast<uint64_t>(cfg_.window_cycles) &&
      length >= cfg_.window_min_ops;
  if (!cycles_done && length < cfg_.window_ops) return;
  const uint64_t merges = f2_l0_merges_;
  const double puts =
      static_cast<double>(Minus(ops.keys_written, f2_window_ops_.keys_written));
  const double gets =
      static_cast<double>(Minus(ops.keys_read, f2_window_ops_.keys_read));
  const double scans =
      static_cast<double>(Minus(ops.seeks, f2_window_ops_.seeks));
  const double total = puts + gets + scans;
  if (total > 0) {
    f2_shares_[0] = puts / total;
    f2_shares_[1] = gets / total;
    f2_shares_[2] = scans / total;
  }
  const double h =
      last_snapshot_ ? static_cast<double>(last_snapshot_->live_sst_bytes) : 0;
  // Input set 2: this window's six values come from its start and from the
  // window before it; its own activity becomes the next window's.
  const F2Activity& p = f2_prev_act_;
  f2_last_state_ = F2StateInputs(
      f2_k_prev_, k0_applied_, f2_start_pending_,
      static_cast<double>(options_.base_level_bytes), f2_start_l0_files_,
      f2_start_deep_max_, p.deep_bytes, p.ops, p.block_probes, p.gets,
      p.stall_ends, p.ends);
  F2Activity done = f2_act_;
  done.ops = length;
  done.block_probes = static_cast<double>(
      Minus(prev_steps_.block_probes, f2_window_steps_.block_probes));
  done.gets =
      static_cast<double>(Minus(prev_steps_.gets, f2_window_steps_.gets));
  const std::vector<double> x =
      F2Features(f2_shares_[0], f2_shares_[1], f2_shares_[2], h, op,
                 k0_applied_, m_applied_, f2_last_state_);
  decisions_.Write(JsonLine("window")
                       .Uint("op0", f2_window_op_)
                       .Uint("op1", op)
                       .Uint("t_us", now)
                       .Features("x", F2FeatureNames(), x)
                       .Uint("k", static_cast<uint64_t>(k0_applied_))
                       .Nums("m", m_applied_)
                       .Nums("settled", f2_window_settled_)
                       .Uint("changed", f2_window_changed_ ? 1 : 0)
                       .Num("h", h)
                       .Uint("merges", merges)
                       .Str("cut", cycles_done ? "cycle" : "ops")
                       .str());
  f2_have_window_ = true;
  f2_boundary_ = true;
  f2_recent_x_.push_back(x);
  while (f2_recent_x_.size() >
         static_cast<size_t>(std::max(cfg_.trial_recent, 1))) {
    f2_recent_x_.pop_front();
  }
  f2_prev_act_ = done;
  open_window();
}

std::vector<DecisionRecord> Controller::DecideLearned2(
    const RLTreeSnapshot& snapshot, const RLOpCounts& ops,
    const std::vector<RLLevelReadCounts>& reads, uint64_t now) {
  const Bounds& b = cfg_.bounds;
  View v =
      MakeView(options_, snapshot, stats_, ops, reads, m_target_, k0_target_);
  if (n_ > 1) v.k0_live_cap = LiveK0Cap(v.C[1], v.F);
  const Bounds b0 = L0Bounds(b, v.k0_live_cap);
  f2_C_ = v.C;
  const uint64_t op = ops.total();
  std::vector<double> m = m_target_;
  int K = k0_target_;
  std::vector<DecisionRecord> made;
  if (!f2_have_window_) return made;
  // Cycle windows: decisions only where a window closed at this poll.
  if (cfg_.window_cycles > 0 && !f2_boundary_) return made;
  const double h = static_cast<double>(snapshot.live_sst_bytes);
  std::uniform_real_distribution<double> unit(0.0, 1.0);
  for (int level = 0; level <= v.last && level < n_; ++level) {
    const int j = std::max(level, 1);
    if (j >= n_ || j >= static_cast<int>(v.C.size())) continue;
    const double cap = v.C[j] * m[j];
    if (!(cap > 0)) continue;
    F2Agent& a = f2_[level];
    const double inflow = F2Inflow(level);
    const bool trial = level == 0 && cfg_.k_trials;
    const bool frozen = level > 0 && cfg_.deep_frozen;
    // F2: settled since the last change, a measurement stretch since the
    // last decision (the trial keeps its own schedule).
    if (!trial) {
      if (!F2Settled(level)) continue;
      if (inflow - a.inflow_at_decision < cfg_.measure_turnovers * cap) continue;
      if (static_cast<double>(Minus(op, a.decision_op)) < cfg_.min_decision_ops) {
        continue;
      }
    }
    int trial_k = K;
    std::string trial_reason;
    F2TrialNote note;
    if (trial && !F2TrialStep(&trial_k, b0.k0_min, b0.k0_cap, op,
                              &trial_reason, &note)) {
      continue;
    }
    const std::vector<double> x = F2Features(f2_shares_[0], f2_shares_[1],
                                             f2_shares_[2], h, op, K, m,
                                             f2_last_state_);
    Mask mask{};
    mask[0] = true;
    std::array<double, kNumActions> after{};
    int own = -1;
    double old_value = 0;
    if (level == 0) {
      own = kF2LogK;
      old_value = K;
      if (K - 1 >= b0.k0_min) {
        mask[1] = true;
        after[1] = std::log2(static_cast<double>(K - 1));
      }
      if (K + 1 <= b0.k0_cap) {
        mask[2] = true;
        after[2] = std::log2(static_cast<double>(K + 1));
      }
    } else {
      old_value = m[level];
      if (level <= kF2Levels && b.alpha > 1) {
        own = kF2LogM1 + level - 1;
        const double down = m[level] / b.alpha, up = m[level] * b.alpha;
        if (down >= b.m_min * (1 - 1e-9)) {
          mask[1] = true;
          after[1] = std::log2(down);
        }
        if (up <= b.m_max * (1 + 1e-9)) {
          mask[2] = true;
          after[2] = std::log2(up);
        }
      }
    }
    if (frozen) mask = Mask{true, false, false, false};
    const double u_explore = unit(rng_);
    const double u_pick = unit(rng_);
    const std::vector<const Model*> models = weights_.FindAll(Agent::kF, level);
    // A trial's means are for the log only: its schedule and verdicts move K.
    F2Choice choice =
        F2Decide(models, x, own, after, mask, trial ? 0.0 : cfg_.explore,
                 cfg_.vote_share, u_explore, u_pick, cfg_.min_effect);
    if (frozen) {
      choice.action = Action::kHold;
      choice.reason = "frozen";
    } else if (trial) {
      choice.action = trial_k < K   ? Action::kCompact
                      : trial_k > K ? Action::kDefer
                                    : Action::kHold;
      choice.reason = trial_reason;
      if (!mask[static_cast<int>(choice.action)]) {
        // The schedule keeps to the bounds; a refused value holds instead.
        choice.action = Action::kHold;
        choice.reason = trial_reason + "_refused";
      }
    }
    double new_value = old_value;
    if (choice.action == Action::kCompact) {
      new_value = level == 0 ? K - 1 : m[level] / b.alpha;
    } else if (choice.action == Action::kDefer) {
      new_value = level == 0 ? K + 1 : m[level] * b.alpha;
    }
    if (level == 0) {
      K = static_cast<int>(std::lround(new_value));
      l0_.anchor = K;
      l0_.offset = 0;
    } else {
      m[level] = new_value;
      controls_[level].anchor = new_value;
      controls_[level].timing = 1;
    }
    if (new_value != old_value) F2Changed(level, op);
    a.decision_op = op;
    a.inflow_at_decision = inflow;

    DecisionRecord r;
    r.id = next_id_++;
    r.level = level;
    r.op = op;
    r.t_us = now;
    r.mode = cfg_.mode_name;
    r.agent = Agent::kF;
    r.mask = mask;
    r.b = Values{};
    r.q.assign(choice.mean.begin(), choice.mean.end());
    r.weights = models.empty() ? 0 : weights_.version;
    r.action = choice.action;
    r.reason = choice.reason;
    r.old_value = level == 0 ? k0_applied_ : m_applied_[level];
    r.requested = new_value;
    r.anchor = new_value;
    r.timing = level == 0 ? 0 : 1;
    decisions_.Write(JsonLine("f2")
                         .Uint("id", r.id)
                         .Uint("level", static_cast<uint64_t>(level))
                         .Uint("op", op)
                         .Str("move", F2ActionName(choice.action))
                         .Str("greedy", F2ActionName(choice.greedy))
                         .Str("reason", choice.reason)
                         .Uint("votes", static_cast<uint64_t>(choice.votes))
                         .Uint("need", static_cast<uint64_t>(choice.need))
                         .Uint("members", static_cast<uint64_t>(choice.members))
                         .Num("old", old_value)
                         .Num("new", new_value)
                         .Num("inflow_turnovers", (inflow - a.inflow_at_change) / cap)
                         .NumsOrNull("mean", r.q)
                         .Features("x", F2FeatureNames(), x)
                         .str());
    if (trial) {
      const double nan = std::numeric_limits<double>::quiet_NaN();
      decisions_.Write(
          JsonLine("trial")
              .Uint("id", r.id)
              .Uint("op", op)
              .Uint("number", static_cast<uint64_t>(note.number))
              .Str("reason", choice.reason)
              .Uint("k_inc", static_cast<uint64_t>(note.inc))
              .Uint("k_cand", static_cast<uint64_t>(note.cand))
              .Uint("blocks", static_cast<uint64_t>(note.blocks))
              .Uint("judged", note.judged ? 1 : 0)
              .Num("effect", note.judged ? note.verdict.effect : nan)
              .Uint("cheaper", static_cast<uint64_t>(note.verdict.cheaper))
              .Uint("dearer", static_cast<uint64_t>(note.verdict.dearer))
              .Uint("need", static_cast<uint64_t>(note.verdict.need))
              .Uint("members", static_cast<uint64_t>(note.verdict.members))
              .Num("k_new", new_value)
              .str());
    }
    Opening next;
    next.agent = Agent::kF;
    next.state = x;
    next.mask = mask;
    next.b = Values{};
    next.id = r.id;
    next.has_action = true;
    next.action = choice.action;
    next.value_before = old_value;
    next.value_after = new_value;
    CloseInterval(level, v, next, op);
    last_decision_op_[level] = op;
    std::deque<uint64_t>& points = decision_ops_[level];
    points.push_back(op);
    while (points.size() > 256) points.pop_front();
    made.push_back(r);
  }
  if (made.empty()) return made;
  const std::vector<double> before = m;
  for (int level : Repair(&m, v.T, b)) {
    controls_[level].anchor = m[level];
    controls_[level].timing = 1;
    F2Changed(level, op);
    decisions_.Write(JsonLine("repair")
                         .Uint("level", static_cast<uint64_t>(level))
                         .Uint("op", op)
                         .Num("old", before[level])
                         .Num("new", m[level])
                         .Str("reason", "targets must not shrink going down")
                         .str());
  }
  m_target_ = m;
  k0_target_ = K;
  if (m_target_ != m_applied_ || k0_target_ != k0_applied_) {
    if (pending_first_id_ == 0) pending_first_id_ = made.front().id;
    last_id_ = made.back().id;
  }
  return made;
}

// --- Turn mode -------------------------------------------------------------

View Controller::TurnWindowView(const RLTreeSnapshot& snapshot,
                                const RLOpCounts& ops,
                                const std::vector<RLLevelReadCounts>& reads) const {
  View w = MakeView(options_, snapshot, stats_, ops, reads, m_applied_,
                    k0_applied_);
  double flushes = 0, flushed = 0;
  w.ops = w.gets = w.scans = w.user_bytes = 0;
  for (auto* f : {&w.probes, &w.hit_reads, &w.fp_reads, &w.seeks,
                  &w.get_reopens, &w.iter_reopens}) {
    f->assign(n_, 0.0);
  }
  for (const TurnActivity& a : turn_ring_) {
    w.ops += a.ops;
    w.gets += a.gets;
    w.scans += a.scans;
    w.user_bytes += a.user_bytes;
    flushes += a.flushes;
    flushed += At(a.inflow, 0);
    for (int i = 0; i < n_; ++i) {
      w.probes[i] += At(a.probes, i);
      w.hit_reads[i] += At(a.hit_reads, i);
      w.fp_reads[i] += At(a.fp_reads, i);
      w.seeks[i] += At(a.seeks, i);
      w.get_reopens[i] += At(a.get_reopens, i);
      w.iter_reopens[i] += At(a.iter_reopens, i);
    }
  }
  w.F = flushes > 0 ? flushed / flushes : 0.0;
  return w;
}

void Controller::TurnJob(const RLJobRecord& job) {
  using Kind = RLJobRecord::Kind;
  if (!job.ok) return;
  if (job.kind == Kind::kFlushEnd) {
    turn_act_.flushes += 1;
    turn_act_.inflow[0] += static_cast<double>(job.x);
    return;
  }
  if (job.kind != Kind::kCompactionEnd) return;
  const int out = job.output_level;
  // Inflow is the net bytes a job lands one or more levels down; a job
  // whose output is its own level moves nothing between levels.
  if (out <= job.start_level || out < 0 || out >= n_) return;
  if (job.trivial) {
    turn_act_.inflow[out] += static_cast<double>(job.s);
    return;
  }
  turn_act_.merge_bytes +=
      static_cast<double>(job.s) + static_cast<double>(job.o);
  turn_act_.inflow[out] +=
      static_cast<double>(job.x) - static_cast<double>(job.o);
}

bool Controller::TurnPoll(const RLTreeSnapshot& snapshot, const RLOpCounts& ops,
                          const std::vector<RLLevelReadCounts>& reads,
                          uint64_t now, std::string* error) {
  const uint64_t op = ops.total();
  if (op >= turn_next_op_) {
    return TurnBoundary(snapshot, ops, reads, now, /*final=*/false, error);
  }
  const bool changed = TurnTopUps(snapshot, op, now);
  return Flush(op, now, changed, error);
}

bool Controller::TurnBoundary(const RLTreeSnapshot& snapshot,
                              const RLOpCounts& ops,
                              const std::vector<RLLevelReadCounts>& reads,
                              uint64_t now, bool final, std::string* error) {
  const TurnConfig& tc = cfg_.turn;
  const Ladder& kl = turn_k_ladder_;
  const Ladder& ml = turn_m_ladder_;
  const uint64_t op = ops.total();
  const uint64_t closed = turn_index_;
  const uint64_t op0 = turn_op0_;

  // 1. Close the open turn; its activity joins the forecasts' ring.
  TurnActivity done = turn_act_;
  done.ops = static_cast<double>(Minus(op, op0));
  done.puts = static_cast<double>(Minus(ops.keys_written, turn_ops0_.keys_written));
  done.gets = static_cast<double>(Minus(ops.keys_read, turn_ops0_.keys_read));
  done.scans = static_cast<double>(Minus(ops.seeks, turn_ops0_.seeks));
  for (int i = 0; i < n_ && i < static_cast<int>(reads.size()) &&
                  i < static_cast<int>(turn_reads0_.size());
       ++i) {
    done.probes[i] =
        static_cast<double>(Minus(reads[i].probes, turn_reads0_[i].probes));
    const RLLevelReadCounts& now_r = reads[i];
    const RLLevelReadCounts& start_r = turn_reads0_[i];
    done.hit_reads[i] =
        static_cast<double>(Minus(now_r.filter_hits, start_r.filter_hits));
    done.fp_reads[i] =
        static_cast<double>(Minus(now_r.filter_passes, start_r.filter_passes)) -
        done.hit_reads[i];
    done.seeks[i] = static_cast<double>(Minus(now_r.seeks, start_r.seeks));
    done.get_reopens[i] =
        static_cast<double>(Minus(now_r.get_reopens, start_r.get_reopens));
    done.iter_reopens[i] =
        static_cast<double>(Minus(now_r.iter_reopens, start_r.iter_reopens));
  }
  done.user_bytes =
      static_cast<double>(Minus(ops.bytes_written, turn_ops0_.bytes_written));
  // The closed turn's read counts: L0's for its bill (turn_l0_bill), every
  // level's for the per-level read log (level_reads); the same differences.
  std::vector<RLLevelReadCounts> turn_reads;
  if (tc.l0_bill || cfg_.level_reads) turn_reads = Delta(reads, turn_reads0_);
  const std::string l0_read = tc.l0_bill ? JsonL0Read(turn_reads) : std::string();
  const std::string level_reads =
      cfg_.level_reads ? JsonLevelReads(turn_reads) : std::string();
  turn_ring_.push_back(done);
  while (turn_ring_.size() > static_cast<size_t>(std::max(1, tc.forecast_turns))) {
    turn_ring_.pop_front();
  }
  turn_act_ = TurnActivity();
  turn_act_.inflow.assign(n_, 0.0);
  turn_act_.probes.assign(n_, 0.0);
  for (auto* f : {&turn_act_.hit_reads, &turn_act_.fp_reads, &turn_act_.seeks,
                  &turn_act_.get_reopens, &turn_act_.iter_reopens}) {
    f->assign(n_, 0.0);
  }
  turn_op0_ = op;
  turn_ops0_ = ops;
  turn_reads0_ = reads;
  const uint64_t step = static_cast<uint64_t>(std::max(1.0, tc.turn_ops));
  while (turn_next_op_ <= op) turn_next_op_ += step;
  ++turn_index_;
  for (TurnDefer& d : turn_defer_) d = TurnDefer();
  const uint64_t mid_applies = applies_ok_ - turn_applies_at_line_;
  turn_applies_at_line_ = applies_ok_;

  // 2. The tree now, with the forecasts and the closed turn's counters.
  TurnTree t;
  t.num_levels = n_;
  t.T = options_.level_multiplier;
  t.C.assign(n_, 0.0);
  for (int i = 1; i < n_; ++i) {
    t.C[i] = static_cast<double>(options_.base_level_bytes) * std::pow(t.T, i - 1);
  }
  t.B = Held(snapshot, n_);
  t.B_all.assign(n_, 0.0);
  t.score.assign(n_, 0.0);
  for (int i = 0; i < n_ && i < static_cast<int>(snapshot.levels.size()); ++i) {
    t.B_all[i] = static_cast<double>(snapshot.levels[i].bytes);
    t.score[i] = snapshot.levels[i].score;
    if (i >= 1 && snapshot.levels[i].bytes > 0) t.last = i;
  }
  t.m_applied = m_applied_;
  const double F = stats_.flush_file_bytes;
  const double wb = static_cast<double>(options_.write_buffer_size);
  const double tf = static_cast<double>(options_.target_file_size_base);
  const double tm = std::max(1, options_.target_file_size_multiplier);
  t.file_bytes.assign(n_, wb);
  if (F > 0) t.file_bytes[0] = F;
  for (int i = 1; i < n_; ++i) {
    if (tf > 0) t.file_bytes[i] = tf * std::pow(tm, i - 1);
  }
  if (!snapshot.levels.empty()) {
    const auto& l0 = snapshot.levels[0];
    t.n0_all = std::max(0, l0.num_files);
    t.n0 = std::max(0, l0.num_files - l0.num_files_compacting);
  }
  t.K_applied = k0_applied_;
  t.K_cfg = options_.l0_trigger;
  t.K_slow = options_.l0_slowdown_trigger;
  t.k_live_cap = n_ > 1 ? LiveK0Cap(t.C[1], F) : 0;
  t.pending = static_cast<double>(snapshot.pending_compaction_bytes);
  t.soft_limit = static_cast<double>(options_.soft_pending_bytes_limit);
  double ring_ops = 0, ring_flushes = 0, ring_merge = 0;
  std::vector<double> ring_inflow(n_, 0.0);
  for (const TurnActivity& a : turn_ring_) {
    ring_ops += a.ops;
    ring_flushes += a.flushes;
    ring_merge += a.merge_bytes;
    for (int i = 0; i < n_ && i < static_cast<int>(a.inflow.size()); ++i) {
      ring_inflow[i] += a.inflow[i];
    }
  }
  // The last forecast_turns turns' rates, scaled to one turn's operations.
  const double scale = ring_ops > 0 ? tc.turn_ops / ring_ops : 0.0;
  t.f_hat = ring_flushes * scale;
  t.X_bar = ring_merge * scale;
  t.I_hat.assign(n_, 0.0);
  for (int i = 0; i < n_; ++i) t.I_hat[i] = ring_inflow[i] * scale;
  const double total = done.puts + done.gets + done.scans;
  if (total > 0) {
    t.put_share = done.puts / total;
    t.get_share = done.gets / total;
    t.scan_share = done.scans / total;
  }
  t.stall_share = done.polls > 0 ? done.stall_polls / done.polls : 0.0;
  t.busy_share = done.polls > 0 ? done.busy_polls / done.polls : 0.0;
  t.probes_per_get.assign(n_, 0.0);
  for (int i = 0; i < n_; ++i) {
    t.probes_per_get[i] = done.gets > 0 ? At(done.probes, i) / done.gets : 0.0;
  }

  // 3. The design's order (as ~/node_ops/diag/2026-11-07-turn-core/trace.cc):
  // decay first (unless the run turned it off, turn_decay 0), then the
  // state, the shaping's owed work and the masks at the decayed anchors.
  std::vector<bool> waited(n_, false);
  if (!final) waited = DecayStep(tc.decay, t, tc, kl, ml, &turn_anchors_);
  const TurnSettings rungs = RungSettings(t, kl, ml, turn_anchors_);
  const std::vector<double> owed = OwedWork(t, rungs.m, rungs.K);
  const TurnSettings base = AnchorSettings(t, tc, kl, ml, turn_anchors_);
  const std::vector<double> x =
      TurnInputs(t, tc, turn_anchors_, base, rungs, owed);
  std::vector<TurnMask> masks = Masks(t, tc, kl, ml, turn_anchors_, base);
  // The level clock (turn_periods): a level between its decision turns holds
  // only, so the logged masks, the greedy choice and the exploration all see
  // it. No periods: nothing changes.
  const bool clocked = !tc.periods.empty();
  const std::vector<bool> decided = ClockMasks(tc, closed, &masks);
  std::vector<std::array<double, kNumSlowFeatures>> slow_x;
  std::vector<std::vector<bool>> rung_masks;
  const bool any_target_rungs = tc.target_rungs || tc.l0_target_rungs;
  if (tc.target_rungs) slow_x = UpdateSlowEma(t, tc.acting, &turn_slow_ema_);
  if (any_target_rungs) {
    rung_masks = RungMasks(t, tc, kl, ml, turn_anchors_, base, decided);
    // Project rung_masks onto the 4-action summary masks so logged masks agree
    // with the directional action logged from PickTargetRung.
    const int from = tc.l0_target_rungs ? 0 : 1;
    const int to = tc.target_rungs ? tc.acting : std::min(tc.acting, 1);
    for (int i = from; i < to && i < n_; ++i) {
      const int rn = RungIndex(i == 0 ? kl : ml, turn_anchors_[i].a);
      bool can_down = false, can_up = false;
      for (int r = 0; r < static_cast<int>(rung_masks[i].size()); ++r) {
        if (!rung_masks[i][r]) continue;
        if (r < rn) can_down = true;
        if (r > rn) can_up = true;
      }
      masks[i] = TurnMask{true, can_down, false, can_up};
    }
  }
  std::vector<double> anchors(n_, 0.0);
  for (int i = 0; i < n_; ++i) anchors[i] = turn_anchors_[i].a;

  JsonLine line("turn");
  line.Uint("t", closed)
      .Uint("op0", op0)
      .Uint("op1", op)
      .Uint("t_us", now)
      .Uint("final", final ? 1 : 0)
      .Features("x", TurnFeatureNames(tc.acting), x)
      .Raw("masks", JsonMasks(masks))
      .Nums("anchors", anchors)
      .Num("rung_k", rungs.K)
      .Nums("rung_m", rungs.m)
      .Num("base_k", base.K)
      .Nums("base_m", base.m)
      .Nums("owed", owed)
      .Nums("B", t.B)
      .Nums("C", t.C)
      .Num("pending", t.pending)
      .Num("f_hat", t.f_hat)
      .Nums("I_hat", t.I_hat)
      .Num("X_bar", t.X_bar)
      .Num("ops", done.ops)
      .Num("flushes", done.flushes)
      .Num("merge_bytes", done.merge_bytes)
      .Nums("inflow", done.inflow)
      .Num("polls", done.polls)
      .Uint("mid_applies", mid_applies)
      .Raw("decay_waited", JsonBools(waited));
  if (tc.l0_bill) line.Raw("l0_read", l0_read);
  if (cfg_.level_reads) line.Raw("level_reads", level_reads);
  if (clocked) line.Raw("decided", JsonBools(decided));
  if (tc.target_rungs) line.Raw("slow_x", JsonSlowX(slow_x));
  if (any_target_rungs) line.Raw("rung_masks", JsonRungMasks(rung_masks));
  if (final) {
    decisions_.Write(line.Num("applied_k", k0_applied_)
                         .Nums("applied_m", m_applied_)
                         .str());
    return true;
  }

  // 4. Choose: a newer net if one is there, greedy, then one level explores.
  TurnWeights(op, now);
  if (fallback_) return true;  // an invalid weights file: native from here
  const double eps = ExploreRate(tc, static_cast<double>(closed));
  const TurnNet* net_now = turn_have_net_ ? &turn_net_ : nullptr;
  // With heads (turn_heads): every head's scores, and each level from 1 on
  // acts on its active head, redrawn from its own stream at its first line
  // and every head_turns turns. "scores" are the active heads'.
  HeadScores all;
  std::vector<std::array<double, kNumActions>> scores;
  if (tc.heads > 1) {
    all = TurnHeadScores(net_now, x, tc.acting, tc.heads, tc.hold_ref);
    for (int i = 1; i < tc.acting && i < n_; ++i) {
      if (RedrawHead(tc, closed, turn_head_[i])) {
        std::uniform_int_distribution<int> pick(0, tc.heads - 1);
        turn_head_[i] = pick(turn_head_rngs_[i]);
      }
    }
    scores = ActiveScores(all, turn_head_);
  } else {
    scores = TurnScores(net_now, x, tc.acting, tc.hold_ref);
  }
  // The L0 prior (turn_prior): L0's greedy choice is the net's score minus
  // the October L0 formula's change of one turn's cost over the forecast
  // window, in the reward's units (the weights' spread; 1 before the first
  // push, when every net score is 0 and only the prior's order matters).
  // "scores" stays the net's alone; "prior" and "prior_spread" are logged.
  Values prior{};
  const double spread = turn_have_net_ ? turn_net_.spread : 1.0;
  std::vector<std::array<double, kNumActions>> acted = scores;
  if (tc.prior && !acted.empty()) {
    const L0Rungs k = L0RungMoves(t, kl, turn_anchors_[0].a, tc.renew_band);
    prior = L0TurnPrior(TurnWindowView(snapshot, ops, reads), cfg_, k.now,
                        k.up, k.down);
    for (int a = 0; a < kNumActions; ++a) acted[0][a] -= prior[a] / spread;
  }
  std::vector<Action> greedy = Greedy(acted, masks);
  std::vector<Action> actions = greedy;
  // The agreement rule (turn_head_agree): a deep move most heads do not
  // prefer over hold is held. Its shares are logged with the rule off too.
  std::vector<double> agree;
  std::vector<bool> agree_blocked;
  if (tc.heads > 1) {
    agree = AgreeHeads(all, tc.head_agree, &actions, &agree_blocked);
  }
  // The fast levels' exploration never draws a slow level; each slow level
  // explores by itself at its own decision turns (ExploreSlow). With
  // turn_l0_explore_own L0 has its own coin on rng_ and the deeper fast
  // levels share one draw on the second stream ("explored" is then that
  // draw's level, never 0; "explored_l0" is L0's coin). With heads or
  // turn_target_rungs only L0 takes random tries (HeadedMasks).
  const std::vector<TurnMask> fast =
      HeadedMasks(tc, clocked ? FastMasks(tc, masks) : masks);
  bool explored_l0 = false;
  int explored =
      tc.l0_explore_own
          ? ExploreL0Own(eps, fast, &actions, &rng_, &turn_deep_rng_,
                         &explored_l0)
          : Explore(eps, fast, &actions, &rng_);
  if (tc.l0_explore_own) line.Uint("explored_l0", explored_l0 ? 1 : 0);
  std::vector<bool> explored_slow;
  if (clocked && (tc.heads > 1 || tc.target_rungs)) {
    explored_slow.assign(masks.size(), false);
  } else if (clocked) {
    explored_slow =
        ExploreSlow(tc, masks, decided, &turn_slow_decisions_, &actions,
                    tc.l0_explore_own ? &turn_deep_rng_ : &rng_);
  }
  // turn_deep_explore_trained: the draws above are made as ever; a deep level
  // whose own net has not trained keeps its greedy action (hold), and a try
  // drawn for it is dropped, not logged as explored. "net_trained" is each
  // level's state.
  if (tc.deep_explore_trained) {
    const TurnNet* net = turn_have_net_ ? &turn_net_ : nullptr;
    const std::vector<bool> dropped =
        DropUntrainedTries(net, greedy, &actions, &explored, &explored_slow);
    std::vector<bool> trained(dropped.size(), false);
    for (size_t i = 0; i < trained.size(); ++i) {
      trained[i] = TurnLevelTrained(net, static_cast<int>(i));
    }
    line.Raw("net_trained", JsonBools(trained))
        .Raw("explore_dropped", JsonBools(dropped));
  }
  if (clocked) line.Raw("explored_slow", JsonBools(explored_slow));
  if (tc.heads > 1) {
    std::vector<double> head(tc.acting, 0.0);
    for (int i = 1; i < tc.acting && i < n_; ++i) head[i] = turn_head_[i];
    line.Nums("head", head)
        .Raw("head_scores", JsonHeadScores(all))
        .Nums("agree", agree)
        .Raw("agree_blocked", JsonBools(agree_blocked));
  }
  std::vector<int> target_rung;
  if (any_target_rungs) {
    const int n_rungs = tc.target_rungs ? static_cast<int>(ml.rungs.size()) : 0;
    const int n_k_rungs = tc.l0_target_rungs ? static_cast<int>(kl.rungs.size()) : 0;
    const std::vector<std::vector<double>> rung_scores =
        TurnRungScores(net_now, slow_x, tc.acting, n_rungs, n_k_rungs);
    std::vector<int> rung_now(tc.acting, -1);
    std::vector<int> greedy_rung(tc.acting, -1);
    target_rung.assign(tc.acting, -1);
    if (tc.l0_target_rungs && n_ > 0) {
      const int rn0 = RungIndex(kl, turn_anchors_[0].a);
      rung_now[0] = rn0;
      const int pick0 = PickTargetRung(rung_scores[0], rung_masks[0], rn0,
                                       tc.l0_switch_margin);
      greedy_rung[0] = pick0;
      target_rung[0] = pick0;
      const Action dir0 = pick0 > rn0 ? Action::kExpand
                          : pick0 < rn0 ? Action::kCompact
                                        : Action::kHold;
      greedy[0] = dir0;
      actions[0] = dir0;
    }
    for (int i = 1; i < (tc.target_rungs ? tc.acting : 1) && i < n_; ++i) {
      const int rn = RungIndex(ml, turn_anchors_[i].a);
      rung_now[i] = rn;
      const int pick = PickTargetRung(rung_scores[i], rung_masks[i], rn,
                                      tc.deep_switch_margin);
      greedy_rung[i] = pick;
      target_rung[i] = pick;
      const Action dir = pick > rn ? Action::kExpand
                         : pick < rn ? Action::kCompact
                                     : Action::kHold;
      greedy[i] = dir;
      actions[i] = dir;
    }
    line.Raw("rung_scores", JsonRungScores(rung_scores))
        .Raw("rung_now", JsonInts(rung_now))
        .Raw("greedy_rung", JsonInts(greedy_rung))
        .Raw("target_rung", JsonInts(target_rung));
  }

  // 5. Encode, the defers' top-up state, and one Apply if the vector changed.
  std::vector<TurnNote> notes;
  const TurnSettings sent =
      any_target_rungs
          ? EncodeTargetRungs(t, tc, kl, ml,
                              actions.empty() ? Action::kHold : actions[0],
                              target_rung, &turn_anchors_, &notes)
          : Encode(t, tc, kl, ml, actions, &turn_anchors_, &notes);
  std::vector<bool> renewed(n_), moved(n_), blocked(n_), overridden(n_);
  for (int i = 0; i < n_; ++i) {
    renewed[i] = notes[i].renewed;
    moved[i] = notes[i].moved;
    blocked[i] = notes[i].guard_blocked;
    overridden[i] = notes[i].overridden;
    if (actions[i] == Action::kDefer && notes[i].overridden) {
      TurnDefer& d = turn_defer_[i];
      d.active = true;
      d.flushes_expected = t.f_hat;
      d.inflow_expected = At(t.I_hat, i);
    }
  }
  m_target_ = sent.m;
  k0_target_ = sent.K;
  const uint64_t before = applies_ok_;
  const bool ok = Flush(op, now, true, error);
  const bool set = applies_ok_ > before;
  turn_applies_at_line_ = applies_ok_;
  for (int i = 0; i < n_; ++i) anchors[i] = turn_anchors_[i].a;
  decisions_.Write(line.Num("eps", eps)
                       .Uint("weights", turn_have_net_ ? turn_net_.version : 0)
                       .Num("explored", explored)
                       .Raw("action", JsonActions(actions))
                       .Raw("greedy", JsonActions(greedy))
                       .Raw("scores", JsonScores(scores))
                       .Raw("prior", tc.prior ? JsonValues(prior) : "null")
                       .Num("prior_spread", spread)
                       .Nums("anchors_after", anchors)
                       .Num("sent_k", sent.K)
                       .Nums("sent_m", sent.m)
                       .Num("applied_k", k0_applied_)
                       .Nums("applied_m", m_applied_)
                       .Uint("set", set ? 1 : 0)
                       .Raw("renewed", JsonBools(renewed))
                       .Raw("moved", JsonBools(moved))
                       .Raw("guard_blocked", JsonBools(blocked))
                       .Raw("overridden", JsonBools(overridden))
                       .str());
  return ok;
}

bool Controller::TurnTopUps(const RLTreeSnapshot& snapshot, uint64_t op,
                            uint64_t now) {
  const TurnConfig& tc = cfg_.turn;
  bool changed = false;
  const std::vector<double> held = Held(snapshot, n_);
  for (int i = 0; i < n_; ++i) {
    TurnDefer& d = turn_defer_[i];
    if (!d.active) continue;
    // The raise the bounds (or the turn's top-up count) refuse: the defer
    // is broken, and RocksDB compacts as the setting allows.
    const auto broken = [&](const char* why) {
      d.active = false;
      decisions_.Write(JsonLine("defer_broken")
                           .Uint("t", turn_index_)
                           .Uint("level", static_cast<uint64_t>(i))
                           .Uint("op", op)
                           .Uint("t_us", now)
                           .Str("reason", why)
                           .Uint("topups", static_cast<uint64_t>(d.topups))
                           .str());
    };
    double before = 0, after = 0;
    if (i == 0) {
      if (snapshot.levels.empty()) continue;
      const auto& l0 = snapshot.levels[0];
      const int n0 = std::max(0, l0.num_files - l0.num_files_compacting);
      int K = k0_target_;
      if (n0 + 1 < K) continue;  // not within one file of due
      if (d.topups >= tc.max_topups) {
        broken("max_topups");
        continue;
      }
      const double left = std::max(0.0, d.flushes_expected - turn_act_.flushes);
      const int cap = LiveK0Cap(static_cast<double>(options_.base_level_bytes),
                                stats_.flush_file_bytes);
      if (!TopUpL0(n0, left, cap, tc.k_defer_max, &K)) {
        broken("bounds");
        continue;
      }
      if (K == k0_target_) continue;
      before = k0_target_;
      after = K;
      k0_target_ = K;
    } else {
      const double C = static_cast<double>(options_.base_level_bytes) *
                       std::pow(options_.level_multiplier, i - 1);
      double m = m_target_[i];
      if (!(C > 0) || held[i] / (m * C) < 1 / (1 + tc.margin / 2)) continue;
      if (d.topups >= tc.max_topups) {
        broken("max_topups");
        continue;
      }
      const double left =
          std::max(0.0, d.inflow_expected - At(turn_act_.inflow, i));
      const double below_T = i + 1 < n_
                                 ? m_target_[i + 1] * options_.level_multiplier
                                 : std::numeric_limits<double>::infinity();
      if (!TopUpLevel(held[i], C, left, tc.margin, below_T, &m)) {
        broken("bounds");
        continue;
      }
      if (m == m_target_[i]) continue;
      before = m_target_[i];
      after = m;
      m_target_[i] = m;
    }
    ++d.topups;
    changed = true;
    decisions_.Write(JsonLine("turn_topup")
                         .Uint("t", turn_index_)
                         .Uint("level", static_cast<uint64_t>(i))
                         .Uint("op", op)
                         .Uint("t_us", now)
                         .Num("old", before)
                         .Num("new", after)
                         .Uint("topups", static_cast<uint64_t>(d.topups))
                         .str());
  }
  return changed;
}

void Controller::TurnWeights(uint64_t op, uint64_t now) {
  const double interval_us = cfg_.push_interval_ms * 1000;
  if (turn_weights_checked_ &&
      static_cast<double>(Minus(now, turn_weights_check_us_)) < interval_us) {
    return;
  }
  const bool first = !turn_weights_checked_;
  turn_weights_checked_ = true;
  turn_weights_check_us_ = now;
  uint64_t version = 0;
  std::string error;
  const bool target_rungs = cfg_.turn.target_rungs;
  const bool l0_target_rungs = cfg_.turn.l0_target_rungs;
  const int n_rungs = static_cast<int>(turn_m_ladder_.rungs.size());
  const int n_k_rungs = static_cast<int>(turn_k_ladder_.rungs.size());
  TurnLoad status = PeekTurnVersion(cfg_.weights_path, &version, &error,
                                    target_rungs, l0_target_rungs);
  if (status == TurnLoad::kMissing) {
    if (first && cfg_.weights_required) {
      EnterFallback("weights required but missing: " + error);
    } else if (first) {
      decisions_.Write(JsonLine("turn_weights_missing")
                           .Uint("op", op)
                           .Uint("t_us", now)
                           .Str("path", cfg_.weights_path)
                           .str());
    }
    return;
  }
  if (status == TurnLoad::kInvalid) {
    EnterFallback(error);
    return;
  }
  if (turn_have_net_ && version <= turn_net_.version) return;
  TurnNet net;
  status = LoadTurnNet(cfg_.weights_path, cfg_.turn.arch, cfg_.turn.acting,
                       &net, &error, cfg_.turn.heads, target_rungs, n_rungs,
                       l0_target_rungs, n_k_rungs);
  if (status == TurnLoad::kMissing) return;  // replaced between the reads
  if (status != TurnLoad::kOk) {
    EnterFallback(error);
    return;
  }
  turn_net_ = std::move(net);
  turn_have_net_ = true;
  JsonLine wline("turn_weights");
  wline.Uint("op", op)
      .Uint("t_us", now)
      .Uint("version", turn_net_.version)
      .Str("arch", turn_net_.arch == 1 ? "vdn" : "factored")
      .Uint("nets", turn_net_.nets.size());
  if (turn_net_.l0_target_rungs) wline.Uint("k_rungs", turn_net_.n_k_rungs);
  if (turn_net_.target_rungs) wline.Uint("rungs", turn_net_.n_rungs);
  decisions_.Write(wline.str());
}

NeighbourView Controller::Neighbour(const View& v, int level,
                                   const std::vector<double>& m) const {
  NeighbourView n;
  const Bounds& b = cfg_.bounds;
  if (level == 0) {
    const Bounds b0 = L0Bounds(b, v.k0_live_cap);
    View w = v;
    w.K0 = l0_.K0(b0);
    n.agent = Agent::kL0;
    n.mask = L0Mask(l0_, w.k0, w.K0, b0);
    n.b = L0Prior(w, l0_, cfg_);
    n.state = L0Features(w, l0_, parts_[0], cfg_);
    n.c_bytes = Divisor(v, 0);
    return n;
  }
  const bool last = level == v.last;
  const LevelControl& c = controls_[level];
  n.agent = last ? Agent::kLast : Agent::kInterior;
  n.mask = LevelMask(m, level, last, c, v.phi[level], v.T, b);
  n.b = LevelPrior(v, level, c, cfg_);
  n.state = LevelFeatures(v, level, last, c, parts_[level],
                          stats_.levels[level].wait_carry, cfg_);
  n.c_bytes = Divisor(v, level);
  return n;
}

void Controller::RecordJob(const RLJobRecord& job) {
  using Kind = RLJobRecord::Kind;
  const StepSample sample{job.op, job.steps};
  if (job.kind == Kind::kCompactionBegin || job.kind == Kind::kFlushBegin) {
    auto& begins =
        job.kind == Kind::kFlushBegin ? flush_begins_ : compaction_begins_;
    begins[job.job_id] = sample;
    // A failed job sends no end record: keep the map bounded.
    while (begins.size() > 64) begins.erase(begins.begin());
    return;
  }
  const bool flush = job.kind == Kind::kFlushEnd;
  auto& begins = flush ? flush_begins_ : compaction_begins_;
  const auto it = begins.find(job.job_id);
  const bool has_begin = it != begins.end();
  StepSample begin;
  if (has_begin) {
    begin = it->second;
    begins.erase(it);
  }
  // A failed job is charged nothing (cost_model_v2.jobs_from_host_log).
  if (!job.ok) return;
  const int start = flush ? -1 : job.start_level;
  const int level = flush ? 0 : start;
  if (level < 0 || level >= n_) return;
  const int kind = KindOf(flush, job.trivial, start);
  const double s = flush ? 0.0 : static_cast<double>(job.s);
  const double o = flush ? 0.0 : static_cast<double>(job.o);
  const double x = kind == kMove ? 0.0 : static_cast<double>(job.x);
  const Window w = JobWindow(has_begin, begin, sample, ring_, cfg_.v2.n_win);
  JobLineRecord line;
  line.level = level;
  line.interval = intervals_[level].id;
  line.kind = kind;
  line.job_id = job.job_id;
  line.start_level = start;
  line.output_level = job.output_level;
  line.s = s;
  line.o = o;
  line.x = x;
  line.has_begin = has_begin;
  line.n_begin = begin.op;
  line.n_end = job.op;
  line.win_start = w.start_op;
  line.win_ops = w.ops;
  line.win_own = w.own;
  line.win_counts.assign(w.counts.begin(), w.counts.end());
  if (has_begin) {
    for (const uint64_t point : decision_ops_[level]) {
      line.decision_points += point > begin.op && point < job.op ? 1 : 0;
    }
  }
  transitions_.Write(JobLine(line));
  if (!flush) {
    double read = 0, write = 0;
    Interference(cfg_, kind, s, o, x, Rho(cfg_, w.counts, w.ops), &read,
                 &write);
    stats_.AddCharge(level, job.trivial, read, write);
  }
}

void Controller::PollWeights(uint64_t op, uint64_t now) {
  const double interval_us = cfg_.push_interval_ms * 1000;
  if (weights_polled_ &&
      static_cast<double>(Minus(now, last_weights_poll_us_)) < interval_us) {
    return;
  }
  const bool first = !weights_polled_;
  weights_polled_ = true;
  last_weights_poll_us_ = now;
  uint64_t version = 0;
  std::string error;
  LoadStatus status = PeekVersion(cfg_.weights_path, &version, &error);
  if (status == LoadStatus::kMissing) {
    if (first && cfg_.weights_required) {
      EnterFallback("weights required but missing: " + error);
    } else if (first) {
      decisions_.Write(JsonLine("weights_missing")
                           .Uint("op", op)
                           .Uint("t_us", now)
                           .Str("path", cfg_.weights_path)
                           .str());
    }
    return;
  }
  if (status == LoadStatus::kInvalid) {
    EnterFallback(error);
    return;
  }
  if (version <= weights_.version) return;
  Weights loaded;
  status = LoadWeights(cfg_.weights_path, &loaded, &error);
  if (status == LoadStatus::kMissing) return;  // replaced between the reads
  if (status != LoadStatus::kOk) {
    EnterFallback(error);
    return;
  }
  weights_ = std::move(loaded);
  decisions_.Write(JsonLine("weights")
                       .Uint("op", op)
                       .Uint("t_us", now)
                       .Uint("version", weights_.version)
                       .Uint("models", weights_.models.size())
                       .str());
}

bool Controller::Flush(uint64_t op, uint64_t now, bool new_changes,
                       std::string* error) {
  if (cfg_.mode == Mode::kHoldOnly) return true;
  if (m_target_ == m_applied_ && k0_target_ == k0_applied_) {
    pending_first_id_ = 0;
    return true;
  }
  // A-Impl-5: at most one SetOptions per setoptions_min_interval_ms. Later
  // changes merge into the targets and go in the next call.
  const double interval_us = cfg_.setoptions_min_interval_ms * 1000;
  if (applied_once_ &&
      static_cast<double>(Minus(now, last_apply_us_)) < interval_us) {
    if (new_changes) {
      decisions_.Write(
          JsonLine("apply_held")
              .Uint("op", op)
              .Uint("t_us", now)
              .Uint("first_id", pending_first_id_)
              .Uint("last_id", last_id_)
              .Num("next_t_us",
                   static_cast<double>(last_apply_us_) + interval_us)
              .str());
    }
    return true;
  }
  bool ok = Admissible(m_target_, options_.level_multiplier, cfg_.bounds);
  // ACT-3: RocksDB recomputes every score before SetOptions returns
  // (A-Impl-4), so the snapshot read right after a call should carry the
  // values it sent.
  bool seen = false;
  uint64_t seen_generation = 0;
  uint64_t apply_us = 0;  // the call's wall time (the turn reward's c_set)
  if (!ok) {
    *error = "multipliers inadmissible after repair";
  } else {
    const uint64_t t0 = SteadyMicros();
    ok = host_->Apply(m_target_, k0_target_, error);
    apply_us = Minus(SteadyMicros(), t0);
    applied_once_ = true;
    last_apply_us_ = now;
    if (ok) {
      const auto after = host_->Snapshot();
      seen_generation = after->generation;
      seen = after->level_target_multipliers == m_target_ &&
             after->l0_trigger == k0_target_;
    }
  }
  decisions_.Write(JsonLine("apply")
                       .Uint("op", op)
                       .Uint("t_us", now)
                       .Uint("first_id", pending_first_id_)
                       .Uint("last_id", last_id_)
                       .Nums("m", m_target_)
                       .Num("k0", k0_target_)
                       .Uint("ok", ok ? 1 : 0)
                       .Str("error", *error)
                       .Uint("seen", seen ? 1 : 0)
                       .Uint("seen_generation", seen_generation)
                       .Uint("apply_us", apply_us)
                       .str());
  if (ok) {
    m_applied_ = m_target_;
    k0_applied_ = k0_target_;
    pending_first_id_ = 0;
    ++applies_ok_;
  }
  return ok;
}

// Hold-only's scheduled changes (owner, 2026-10-07: the step-response test
// of the settling condition C3; 2026-10-21: several, for the K-step batch's
// multi-change runs). Each once, in order, at the first poll at or after its
// op, outside the decision cadence; hold-only then holds the new values as
// it held the old ones. Logged as an "apply" line with "scheduled": 1 (and
// the change's index when there are several); a failed call falls back, as
// a failed Flush does.
void Controller::ApplyScheduled(uint64_t op, uint64_t now) {
  const size_t index = next_scheduled_++;
  const ScheduledChange& change = cfg_.schedule[index];
  const int k0 = change.k0 > 0 ? change.k0 : k0_applied_;
  std::string error;
  const bool ok = host_->Apply(change.m, k0, &error);
  bool seen = false;
  uint64_t seen_generation = 0;
  if (ok) {
    const auto after = host_->Snapshot();
    if (after) {
      seen_generation = after->generation;
      seen = after->level_target_multipliers == change.m &&
             after->l0_trigger == k0;
    }
  }
  JsonLine line("apply");
  line.Uint("op", op)
      .Uint("t_us", now)
      .Uint("first_id", 0)
      .Uint("last_id", 0)
      .Nums("m", change.m)
      .Num("k0", k0)
      .Uint("ok", ok ? 1 : 0)
      .Str("error", error)
      .Uint("seen", seen ? 1 : 0)
      .Uint("seen_generation", seen_generation)
      .Uint("scheduled", 1);
  if (cfg_.schedule.size() > 1) line.Uint("index", index);
  decisions_.Write(line.str());
  if (!ok) {
    EnterFallback("scheduled apply failed: " + error);
    return;
  }
  applied_once_ = true;
  last_apply_us_ = now;
  m_applied_ = m_target_ = change.m;
  k0_applied_ = k0_target_ = k0;
  for (int i = 1; i < n_; ++i) controls_[i].timing = m_applied_[i];
  l0_.offset = k0_applied_ - options_.l0_trigger;
}

// Hold-only's per-level read windows (level_reads; log.h "level_reads"): the
// window [lr_op0_, op) closes with every level's counter differences since
// its start, and the next opens at op, so the lines join without a gap; the
// boundaries stay on the start's grid of level_reads_ops (as turns do), and
// the drain's line ("final": 1) ends the last window wherever it stands.
void Controller::LevelReadsWindow(uint64_t op,
                                  const std::vector<RLLevelReadCounts>& reads,
                                  uint64_t now, bool final) {
  decisions_.Write(JsonLine("level_reads")
                       .Uint("w", lr_index_)
                       .Uint("op0", lr_op0_)
                       .Uint("op1", op)
                       .Uint("t_us", now)
                       .Uint("final", final ? 1 : 0)
                       .Raw("level_reads", JsonLevelReads(Delta(reads, lr_reads0_)))
                       .str());
  ++lr_index_;
  lr_op0_ = op;
  lr_reads0_ = reads;
  while (lr_next_op_ <= op) lr_next_op_ += cfg_.level_reads_ops;
}

void Controller::CloseInterval(int level, const View& v, const Opening& next,
                               uint64_t op) {
  const Agent agent = next.agent;
  const std::vector<double>& state = next.state;
  const Mask& mask = next.mask;
  Interval& open = intervals_[level];
  TransitionRecord t;
  t.level = level;
  t.id = open.id;
  t.start_op = open.start_op;
  t.end_op = op;
  t.agent = open.agent;
  t.state = open.state;
  t.mask = open.mask;
  t.b = open.b;
  t.has_action = open.has_action;
  t.action = open.action;
  t.parts = parts_[level];
  if (level < static_cast<int>(v.B.size())) {
    t.b_bytes = v.B[level];
    t.rho_tilde = v.rho_tilde[level];
  }
  t.next_agent = agent;
  t.next_state = state;
  t.next_mask = mask;
  t.next_b = next.b;
  if (level < v.num_levels) {
    t.c_bytes = Divisor(v, level);
    if (level < static_cast<int>(v.N.size())) t.n_ops = v.N[level];
  }
  t.value_before = open.value_before;
  t.value_after = open.value_after;
  t.up = open.up;
  t.down = open.down;
  t.valid = open.valid && open.agent == agent;
  t.invalid = !open.valid ? open.invalid : t.valid ? "" : "agent changed";
  transitions_.Write(TransitionLine(t));

  parts_[level] = LevelParts();
  open = Interval();
  open.id = next.id;
  open.start_op = op;
  open.agent = agent;
  open.state = state;
  open.mask = mask;
  open.b = next.b;
  open.has_action = next.has_action;
  open.action = next.action;
  open.value_before = next.value_before;
  open.value_after = next.value_after;
  open.up = next.up;
  open.down = next.down;
  open.valid = next.has_action && !fallback_ && !draining_;
  open.invalid = open.valid  ? ""
                 : fallback_ ? "fallback"
                 : draining_ ? "drain"
                             : "no decision";
}

void Controller::Invalidate(const std::string& reason) {
  for (Interval& interval : intervals_) {
    if (interval.valid) {
      interval.valid = false;
      interval.invalid = reason;
    }
  }
}

void Controller::EnterFallback(const std::string& reason) {
  if (fallback_) return;
  fallback_ = true;
  const std::vector<double> ones(n_, 1.0);
  const int k0 = options_.l0_trigger;
  // No call when the fallback values are already in effect.
  const bool call = m_applied_ != ones || k0_applied_ != k0;
  std::string error;
  const bool applied = !call || host_->Apply(ones, k0, &error);
  if (applied) {
    m_applied_ = ones;
    k0_applied_ = k0;
    controls_.assign(n_, LevelControl());
    l0_ = L0Control{static_cast<double>(k0), 0};
  }
  m_target_ = m_applied_;
  k0_target_ = k0_applied_;
  pending_first_id_ = 0;
  decisions_.Write(JsonLine("fallback")
                       .Str("reason", reason)
                       .Uint("op", prev_ops_.total())
                       .Uint("t_us", now_())
                       .Uint("call", call ? 1 : 0)
                       .Uint("applied", applied ? 1 : 0)
                       .Str("error", error)
                       .str());
  // A lost or unwritable decision log must not hide the fallback.
  if (!decisions_.open() || decisions_.failed()) {
    fprintf(stderr, "rl_controller: fallback: %s\n", reason.c_str());
  }
  Invalidate("fallback");
}

void Controller::FallbackNoThrow(const std::string& reason) noexcept {
  try {
    EnterFallback(reason);
  } catch (...) {
    fprintf(stderr, "rl_controller: fallback failed: %s\n", reason.c_str());
  }
}

void Controller::CheckLogs() {
  if (decisions_.failed() || transitions_.failed()) {
    EnterFallback("a log write failed");
  }
}

void Controller::Stop() noexcept {
  if (stopped_) return;
  stopped_ = true;
  try {
    host_->SetJobCallback(nullptr);
    {
      std::lock_guard<std::mutex> lock(stop_mu_);
      stop_ = true;
    }
    stop_cv_.notify_all();
    if (thread_.joinable()) thread_.join();
  } catch (...) {
    fprintf(stderr, "rl_controller: error while stopping the thread\n");
  }
  try {
    Poll(false);
    const RLOpCounts ops = host_->OpCounts();
    std::vector<RLLevelReadCounts> reads;
    host_->ReadCounters(&reads);
    reads.resize(n_);
    const View v = last_snapshot_
                       ? MakeView(options_, *last_snapshot_, stats_, ops, reads,
                                  m_applied_, k0_applied_)
                       : View();
    for (int level = 0; level < n_; ++level) {
      Interval& open = intervals_[level];
      if (open.valid) {
        open.valid = false;
        open.invalid = "closed at stop";
      }
      Opening none;
      none.agent = open.agent;
      CloseInterval(level, v, none, ops.total());
    }
    decisions_.Write(JsonLine("stop")
                         .Uint("op", ops.total())
                         .Uint("t_us", now_())
                         .Uint("fallback", fallback_ ? 1 : 0)
                         .Uint("draining", draining_ ? 1 : 0)
                         .str());
  } catch (...) {
    fprintf(stderr, "rl_controller: error while closing the logs\n");
  }
}

}  // namespace rlc

extern "C" void* rl_controller_create(ROCKSDB_NAMESPACE::RLControllerHost* host,
                                      const char* config_path) {
  if (host == nullptr) return nullptr;
  try {
    auto controller =
        std::make_unique<rlc::Controller>(host, config_path ? config_path : "");
    controller->Start();
    return controller.release();
  } catch (...) {
    return nullptr;
  }
}

extern "C" void rl_controller_destroy(void* controller) {
  delete static_cast<rlc::Controller*>(controller);
}

extern "C" int rl_controller_interface_version() {
  return ROCKSDB_NAMESPACE::kRLControllerInterfaceVersion;
}
