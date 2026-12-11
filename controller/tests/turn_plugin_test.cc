// Turn mode in the plugin (plugin.cc TurnPoll, TurnBoundary, TurnTopUps,
// TurnWeights; config.cc's "turn_*" keys): the config's checks, a read-only
// stream that still closes turns and decays, a renew that makes no Apply,
// one Apply per changed vector, a defer's top-up and a broken defer, a
// weights file of the other arch, the drain's final line, and the scores of
// the Python trainer's weights (rl_agent/tests/test_turn_weights.py writes
// the golden files).
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <functional>
#include <map>
#include <set>
#include <sstream>
#include <string>
#include <vector>

#include "gtest/gtest.h"
#include "plugin.h"
#include "test_util.h"
#include "turn.h"

namespace rlc {
namespace {

using test::BaseConfig;
using test::FakeHost;
using test::ReadLines;
using test::TempDir;
using test::WriteConfig;

constexpr int kActing = 5;

const char* const kTurnKeys[] = {
    "turn_ops",          "turn_acting",           "turn_arch",
    "turn_kappa",        "turn_margin",           "turn_sigma_max",
    "turn_glide_share",  "turn_forecast_turns",   "turn_guard_owed_bytes",
    "turn_guard_l0_flushes", "turn_safety_l0_flushes",
    "turn_safety_pending_bytes", "turn_k_defer_max", "turn_renew_band",
    "turn_max_topups",   "turn_explore_start",    "turn_explore_end",
    "turn_explore_turns", "turn_k_rungs",         "turn_m_rungs",
    "turn_decay",        "turn_prior",            "turn_l0_bill",
    "turn_compact_floor"};

// A net of one layer with zero weights: every score is a bias, 1 for
// `action` at `level` and 0 elsewhere, so greedy picks it wherever allowed.
TurnNet BiasNet(uint64_t version, int arch, int level, Action action) {
  TurnNet net;
  net.version = version;
  net.arch = arch;
  net.acting = kActing;
  net.n_in = static_cast<uint32_t>(TurnFeatureNames(kActing).size());
  net.clip = 5;
  net.mean.assign(net.n_in, 0.0);
  net.scale.assign(net.n_in, 1.0);
  const int nets = arch == 0 ? 1 : kActing;
  for (int k = 0; k < nets; ++k) {
    TurnNet::Net n;
    for (uint32_t j = 0; j < net.n_in; ++j) n.view.push_back(static_cast<int32_t>(j));
    TurnNet::Layer l;
    l.out = arch == 0 ? 1 + 4 * kActing : 4;
    l.in = net.n_in;
    l.w.assign(static_cast<size_t>(l.out) * l.in, 0.0);
    l.b.assign(l.out, 0.0);
    if (level >= 0) {
      if (arch == 0) {
        l.b[1 + 4 * level + static_cast<int>(action)] = 1;
      } else if (k == level) {
        l.b[static_cast<int>(action)] = 1;
      }
    }
    n.layers = {l};
    net.nets.push_back(n);
  }
  return net;
}

// A VDN net with bootstrapped heads (turn_heads): L0's net, then `heads` per
// deeper level, each one layer of zero weights, so every score is a bias:
// bias(level, head) gives each net's four.
TurnNet HeadsBiasNet(uint64_t version, int heads,
                     const std::function<std::array<double, 4>(int, int)>& bias) {
  TurnNet net;
  net.version = version;
  net.arch = 1;
  net.acting = kActing;
  net.heads = heads;
  net.n_in = static_cast<uint32_t>(TurnFeatureNames(kActing).size());
  net.clip = 5;
  net.mean.assign(net.n_in, 0.0);
  net.scale.assign(net.n_in, 1.0);
  for (int level = 0; level < kActing; ++level) {
    for (int k = 0; k < (level == 0 ? 1 : heads); ++k) {
      TurnNet::Net n;
      for (uint32_t j = 0; j < net.n_in; ++j) n.view.push_back(static_cast<int32_t>(j));
      TurnNet::Layer l;
      l.out = 4;
      l.in = net.n_in;
      l.w.assign(static_cast<size_t>(l.out) * l.in, 0.0);
      const std::array<double, 4> b = bias(level, k);
      l.b.assign(b.begin(), b.end());
      n.layers = {l};
      net.nets.push_back(n);
    }
  }
  return net;
}

// Written beside and renamed into place, as the trainer writes it.
void WriteNet(const std::string& path, const TurnNet& net) {
  const std::string tmp = path + ".tmp";
  {
    std::ofstream out(tmp, std::ios::binary);
    out << SerializeTurnNet(net);
  }
  std::filesystem::rename(tmp, path);
}

// The value of `key` in a log line: a number, a flat array of numbers or of
// strings (enough for the plugin's own lines).
double Number(const std::string& line, const std::string& key) {
  const size_t at = line.find("\"" + key + "\":");
  if (at == std::string::npos) return NAN;
  return std::strtod(line.c_str() + at + key.size() + 3, nullptr);
}
bool Has(const std::string& line, const std::string& key) {
  return line.find("\"" + key + "\":") != std::string::npos;
}
std::string Body(const std::string& line, const std::string& key) {
  const size_t at = line.find("\"" + key + "\":[");
  if (at == std::string::npos) return "";
  const size_t start = at + key.size() + 4;
  return line.substr(start, line.find(']', start) - start);
}
std::vector<double> Array(const std::string& line, const std::string& key) {
  std::vector<double> out;
  std::stringstream in(Body(line, key));
  for (std::string item; std::getline(in, item, ',');) {
    out.push_back(std::strtod(item.c_str(), nullptr));
  }
  return out;
}
std::vector<std::string> Names(const std::string& line, const std::string& key) {
  std::vector<std::string> out;
  std::stringstream in(Body(line, key));
  for (std::string item; std::getline(in, item, ',');) {
    out.push_back(item.substr(1, item.size() - 2));
  }
  return out;
}
std::string Text(const std::string& line, const std::string& key) {
  const size_t at = line.find("\"" + key + "\":\"");
  if (at == std::string::npos) return "";
  const size_t start = at + key.size() + 4;
  return line.substr(start, line.find('"', start) - start);
}
// A flat object's text, braces included ("" when absent).
std::string Object(const std::string& line, const std::string& key) {
  const size_t at = line.find("\"" + key + "\":{");
  if (at == std::string::npos) return "";
  const size_t start = at + key.size() + 3;
  return line.substr(start, line.find('}', start) - start + 1);
}
// Nested list of numeric lists for `key` (e.g. "masks", "rung_masks").
std::vector<std::vector<double>> Nested(const std::string& line,
                                        const std::string& key) {
  std::vector<std::vector<double>> out;
  const std::string pat = "\"" + key + "\":[[";
  size_t at = line.find(pat);
  if (at == std::string::npos) return out;
  at += pat.size() - 1;
  while (at < line.size() && line[at] == '[') {
    const size_t end = line.find(']', at);
    std::vector<double> m;
    if (end > at + 1) {
      std::stringstream in(line.substr(at + 1, end - at - 1));
      for (std::string item; std::getline(in, item, ',');) {
        m.push_back(std::strtod(item.c_str(), nullptr));
      }
    }
    out.push_back(m);
    at = end + 1;
    if (at < line.size() && line[at] == ',') ++at;
  }
  return out;
}
// Every level's four mask flags ("masks").
std::vector<std::vector<double>> LevelMasks(const std::string& line) {
  return Nested(line, "masks");
}
// L0's four mask flags (the first list of "masks").
std::vector<double> L0Mask(const std::string& line) {
  std::vector<double> out;
  const size_t at = line.find("\"masks\":[[");
  if (at == std::string::npos) return out;
  const size_t start = at + 10;
  std::stringstream in(line.substr(start, line.find(']', start) - start));
  for (std::string item; std::getline(in, item, ',');) {
    out.push_back(std::strtod(item.c_str(), nullptr));
  }
  return out;
}

class TurnTest : public testing::Test {
 protected:
  void SetUp() override { dir_ = TempDir(); }

  std::map<std::string, std::string> Values(
      std::map<std::string, std::string> changes = {}) {
    auto values = BaseConfig(dir_);
    values["cost_model"] = "2";
    for (const char* key : {"c_cr", "c_ib", "lambda"}) values[key] = "0";
    for (const char* key : {"c_job_flush", "c_job_l0", "c_job_deep",
                            "c_job_move", "c_st", "c_mt", "c_get0", "c_sc0",
                            "c_put"}) {
      values[key] = "50";
    }
    values["p_dev"] = "1e9";
    values["n_win"] = "1000";
    for (const char* x : kStepTypeNames) {
      values[std::string("kappa_b_") + x] = "1e-9";
      for (const char* kind : kJobKindNames) {
        values[std::string("kappa_j_") + x + "_" + kind] = "0";
      }
    }
    values["mode"] = "\"turn\"";
    values["seed"] = "1";
    values["weights_path"] = "\"" + weights() + "\"";
    values["push_interval_ms"] = "1";
    values["weights_required"] = "0";
    values["turn_ops"] = "10000";
    values["turn_acting"] = "5";
    values["turn_arch"] = "\"factored\"";
    values["turn_kappa"] = "50";
    values["turn_decay"] = "1";
    values["turn_prior"] = "0";
    values["turn_l0_bill"] = "0";
    values["turn_compact_floor"] = "0";
    values["turn_margin"] = "0.1";
    values["turn_sigma_max"] = "1.3333333333333333";
    values["turn_glide_share"] = "0.5";
    values["turn_forecast_turns"] = "8";
    values["turn_guard_owed_bytes"] = "17179869184";
    values["turn_guard_l0_flushes"] = "4";
    values["turn_safety_l0_flushes"] = "2";
    values["turn_safety_pending_bytes"] = "34359738368";
    values["turn_k_defer_max"] = "18";
    values["turn_renew_band"] = "0.5";
    values["turn_max_topups"] = "2";
    // No exploration unless a test asks: choices come from the test's net.
    values["turn_explore_start"] = "0";
    values["turn_explore_end"] = "0";
    values["turn_explore_turns"] = "200";
    values["turn_k_rungs"] = "\"2:3:4:6:8\"";
    values["turn_m_rungs"] =
        "\"0.5:0.7071067811865476:1:1.4142135623730951:2\"";
    for (const auto& change : changes) values[change.first] = change.second;
    return values;
  }
  std::string Config(std::map<std::string, std::string> changes = {}) {
    return WriteConfig(dir_, Values(std::move(changes)));
  }
  std::string weights() const { return dir_ + "/weights.bin"; }

  // L0 with 3 files, L1 and L2 near due, L3 half full, L4 the last level.
  static void Tree(FakeHost* host) {
    host->SetL0(3);
    host->SetLevel(1, 0.97);
    host->SetLevel(2, 0.97);
    host->SetLevel(3, 0.5);
    host->SetLevel(4, 0.3);
  }
  // 2,500 operations; with `writes`, a flush of `flush_bytes` and an L0->L1
  // merge that lands 1 MiB net at L1.
  void Ops(FakeHost* host, bool writes, uint64_t flush_bytes = 1024 * 1024) {
    if (!writes) {
      host->AddOps(2500, 0);
      return;
    }
    host->AddOps(1000, 1500);
    host->Job(FakeHost::Flush(flush_bytes));
    host->Job(FakeHost::Compaction(false, next_job_, 0, 1, 0, 0));
    host->Job(FakeHost::Compaction(true, next_job_++, 0, 2 << 20, 1 << 20,
                                   2 << 20));
  }
  void Run(Controller* controller, FakeHost* host, int steps, bool writes) {
    for (int i = 0; i < steps; ++i) {
      Ops(host, writes);
      controller->Step();
      clock_us_ += 200000;
    }
  }
  std::vector<std::string> Lines(const std::string& type) const {
    std::vector<std::string> out;
    for (const std::string& l : ReadLines(dir_ + "/decisions.jsonl")) {
      if (l.find("{\"type\":\"" + type + "\"") == 0) out.push_back(l);
    }
    return out;
  }

  std::string dir_;
  uint64_t clock_us_ = 1000000;
  int next_job_ = 10;
};

TEST_F(TurnTest, TheConfigNeedsEveryTurnKeyAndOtherModesRefuseThem) {
  rlc::Config c;
  std::string error;
  ASSERT_TRUE(LoadConfig(Config(), &c, &error)) << error;
  EXPECT_EQ(c.mode, Mode::kTurn);
  EXPECT_DOUBLE_EQ(c.turn.turn_ops, 10000);
  EXPECT_EQ(c.turn.acting, 5);
  EXPECT_EQ(c.turn.arch, 0);
  EXPECT_EQ(c.turn.max_topups, 2);
  EXPECT_TRUE(c.turn.decay);
  EXPECT_FALSE(c.turn.prior);
  EXPECT_DOUBLE_EQ(c.turn.guard_owed_bytes, 16.0 * (1ull << 30));
  EXPECT_EQ(c.turn.k_rungs, (std::vector<double>{2, 3, 4, 6, 8}));
  ASSERT_EQ(c.turn.m_rungs.size(), 5u);
  EXPECT_DOUBLE_EQ(c.turn.m_rungs[1], std::sqrt(0.5));
  EXPECT_TRUE(CheckConfigAgainstHost(c, 4, 20, &error)) << error;
  ASSERT_TRUE(LoadConfig(Config({{"turn_arch", "\"vdn\""}}), &c, &error)) << error;
  EXPECT_EQ(c.turn.arch, 1);
  ASSERT_TRUE(LoadConfig(Config({{"turn_decay", "0"}}), &c, &error)) << error;
  EXPECT_FALSE(c.turn.decay);
  ASSERT_TRUE(LoadConfig(Config({{"turn_prior", "1"}}), &c, &error)) << error;
  EXPECT_TRUE(c.turn.prior);

  for (const char* key : kTurnKeys) {
    auto values = Values();
    values.erase(key);
    EXPECT_FALSE(LoadConfig(WriteConfig(dir_, values), &c, &error)) << key;
    EXPECT_NE(error.find(key), std::string::npos) << key << ": " << error;
  }
  const std::map<std::string, std::string> bad[] = {
      {{"turn_arch", "\"dqn\""}},
      {{"turn_ops", "999"}},
      {{"turn_ops", "10000.5"}},
      {{"turn_acting", "0"}},
      {{"turn_margin", "0"}},
      {{"turn_sigma_max", "1.05"}},
      {{"turn_glide_share", "0"}},
      {{"turn_forecast_turns", "0"}},
      {{"turn_renew_band", "1.5"}},
      {{"turn_decay", "2"}},
      {{"turn_decay", "-1"}},
      {{"turn_decay", "0.5"}},
      {{"turn_prior", "2"}},
      {{"turn_prior", "-1"}},
      {{"turn_explore_start", "1"}},
      {{"turn_k_rungs", "\"2:4:3\""}},
      {{"turn_k_rungs", "\"2:3.5:4\""}},
      {{"turn_k_rungs", "4"}},
      {{"turn_m_rungs", "\"0.5:0.75:2\""}},     // no native rung
      {{"turn_m_rungs", "\"0.5:1:2.5\""}},      // past the fork's bound
      {{"explore", "0.1"}},                     // turn mode has its own rate
      {{"m_max", "1.9"}},                       // the fork's bounds only
      {{"weights_path", "\"\""}},
  };
  for (const auto& change : bad) {
    EXPECT_FALSE(LoadConfig(Config(change), &c, &error))
        << change.begin()->first << " = " << change.begin()->second;
  }
  auto values = Values();
  values.erase("seed");
  EXPECT_FALSE(LoadConfig(WriteConfig(dir_, values), &c, &error));

  // Another mode refuses every turn key.
  for (const char* key : kTurnKeys) {
    auto other = BaseConfig(dir_);
    other[key] = Values()[key];
    EXPECT_FALSE(LoadConfig(WriteConfig(dir_, other), &c, &error)) << key;
    EXPECT_NE(error.find("is for turn"), std::string::npos) << error;
  }

  // Against the host: the K ladder holds the configured trigger, and no
  // trigger the mode sends reaches the slowdown trigger.
  ASSERT_TRUE(LoadConfig(Config({{"turn_k_rungs", "\"2:3:6:8\""}}), &c, &error));
  EXPECT_FALSE(CheckConfigAgainstHost(c, 4, 20, &error));
  ASSERT_TRUE(LoadConfig(Config({{"turn_k_defer_max", "20"}}), &c, &error));
  EXPECT_FALSE(CheckConfigAgainstHost(c, 4, 20, &error));
  ASSERT_TRUE(LoadConfig(Config({{"turn_k_rungs", "\"2:3:4:6:8:24\""}}), &c,
                         &error));
  EXPECT_FALSE(CheckConfigAgainstHost(c, 4, 20, &error));
}

TEST_F(TurnTest, AReadOnlyStreamStillClosesTurnsAndDecays) {
  // v1 compacts L1 at the first boundary; v2 holds everywhere after it.
  WriteNet(weights(), BiasNet(1, 0, 1, Action::kCompact));
  FakeHost host;
  Tree(&host);
  {
    Controller controller(&host, Config({{"turn_kappa", "2"}}),
                          [this] { return clock_us_; });
    ASSERT_FALSE(controller.fallback());
    Run(&controller, &host, 4, /*writes=*/false);
    WriteNet(weights(), BiasNet(2, 0, -1, Action::kHold));
    Run(&controller, &host, 36, /*writes=*/false);
    EXPECT_FALSE(controller.fallback());
  }
  const auto turns = Lines("turn");
  ASSERT_EQ(turns.size(), 10u);  // 100,000 operations, every 10,000
  for (size_t t = 0; t < turns.size(); ++t) {
    const std::string& line = turns[t];
    EXPECT_EQ(Number(line, "t"), static_cast<double>(t));
    EXPECT_EQ(Number(line, "op1"), 10000.0 * (t + 1)) << line;
    EXPECT_EQ(Number(line, "op1") - Number(line, "op0"), 10000.0);
    EXPECT_EQ(Number(line, "get_share"), 1) << line;
    EXPECT_EQ(Number(line, "flushes"), 0);
    EXPECT_EQ(Number(line, "final"), 0);
    const auto action = Names(line, "action");
    ASSERT_EQ(action.size(), 5u);
    EXPECT_EQ(action[1], t == 0 ? "compact" : "hold") << line;
    // L1's anchor went one rung down at turn 0 and decays from there every
    // turn, a <- a exp(-1/kappa), with no write and no flush.
    const double expected = t == 0 ? 0.0 : -0.5 * std::exp(-static_cast<double>(t) / 2);
    EXPECT_NEAR(Array(line, "anchors")[1], expected, 1e-12) << line;
  }
  EXPECT_NEAR(Array(turns[0], "anchors_after")[1], -0.5, 1e-12);
  EXPECT_EQ(Number(turns[1], "weights"), 2);
  // Compact-now sent L1 below its fill, then the glide and the decay took it
  // back to native.
  EXPECT_LT(Array(turns[0], "sent_m")[1], 0.97);
  EXPECT_EQ(Array(turns.back(), "applied_m")[1], 1.0);
  EXPECT_GE(host.Applies(), 2u);
}

TEST_F(TurnTest, WithTheDecayOffHoldKeepsTheSetting) {
  // As above, with turn_decay 0 (DECAY=0): L1 compacts at turn 0, then holds.
  WriteNet(weights(), BiasNet(1, 0, 1, Action::kCompact));
  FakeHost host;
  Tree(&host);
  {
    Controller controller(&host,
                          Config({{"turn_kappa", "2"}, {"turn_decay", "0"}}),
                          [this] { return clock_us_; });
    ASSERT_FALSE(controller.fallback());
    Run(&controller, &host, 4, /*writes=*/false);
    WriteNet(weights(), BiasNet(2, 0, -1, Action::kHold));
    Run(&controller, &host, 36, /*writes=*/false);
    EXPECT_FALSE(controller.fallback());
  }
  const auto starts = Lines("turn_start");
  ASSERT_EQ(starts.size(), 1u);
  EXPECT_EQ(Number(starts[0], "decay"), 0);
  const auto turns = Lines("turn");
  ASSERT_EQ(turns.size(), 10u);
  // One rung down at turn 0, and there it stays, bit for bit: no decay,
  // never a wait.
  const double pressed = Array(turns[0], "anchors_after")[1];
  EXPECT_NEAR(pressed, -0.5, 1e-12);
  EXPECT_EQ(Array(turns[0], "anchors")[1], 0.0);
  for (size_t t = 0; t < turns.size(); ++t) {
    const std::string& line = turns[t];
    EXPECT_EQ(Names(line, "action")[1], t == 0 ? "compact" : "hold") << line;
    if (t > 0) {
      EXPECT_EQ(Array(line, "anchors")[1], pressed) << line;
    }
    EXPECT_EQ(Array(line, "anchors_after")[1], pressed) << line;
    for (double w : Array(line, "decay_waited")) EXPECT_EQ(w, 0) << line;
  }
  // The glide takes L1 down to the lower rung, and holding keeps it there.
  EXPECT_NEAR(Array(turns.back(), "applied_m")[1], std::sqrt(0.5), 1e-12);
  EXPECT_NEAR(Array(turns.back(), "sent_m")[1], std::sqrt(0.5), 1e-12);
}

TEST_F(TurnTest, ARenewMakesNoApplyAndEachChangeIsOneApply) {
  WriteNet(weights(), BiasNet(1, 0, 1, Action::kExpand));
  FakeHost host;
  Tree(&host);
  {
    Controller controller(&host, Config(), [this] { return clock_us_; });
    Run(&controller, &host, 24, /*writes=*/true);
    EXPECT_FALSE(controller.fallback());
  }
  const auto turns = Lines("turn");
  ASSERT_EQ(turns.size(), 6u);
  // Expand: 1 -> sqrt 2 -> 2; at the top every press renews the anchor.
  EXPECT_EQ(Array(turns[0], "sent_m")[1], std::sqrt(2.0));
  EXPECT_EQ(Array(turns[1], "sent_m")[1], 2.0);
  double sets = 0, mids = 0;
  std::vector<double> applied = {1, 1, 1, 1, 1};
  for (size_t t = 0; t < turns.size(); ++t) {
    const std::string& line = turns[t];
    EXPECT_EQ(Names(line, "action")[1], "expand") << line;
    const double set = Number(line, "set");
    sets += set;
    mids += Number(line, "mid_applies");
    // One Apply exactly when the vector changed, carrying it.
    const std::vector<double> sent = Array(line, "sent_m");
    EXPECT_EQ(set, sent != applied ? 1 : 0) << line;
    EXPECT_EQ(Array(line, "applied_m"), sent) << line;
    applied = sent;
    if (t >= 2) {
      EXPECT_EQ(Array(line, "renewed")[1], 1) << line;
      EXPECT_EQ(Array(line, "moved")[1], 0) << line;
      EXPECT_EQ(set, 0) << line;
      EXPECT_NEAR(Array(line, "anchors_after")[1], 1.0, 1e-12) << line;
    }
  }
  EXPECT_EQ(sets, 2);
  EXPECT_EQ(mids, 0);
  EXPECT_EQ(host.Applies(), 2u);
}

TEST_F(TurnTest, ADeferIsToppedUpAndABrokenDeferIsLogged) {
  WriteNet(weights(), BiasNet(1, 0, 0, Action::kDefer));
  FakeHost host;
  Tree(&host);
  {
    Controller controller(&host, Config(), [this] { return clock_us_; });
    // Flushes of 512 KiB: F = 0.5 MiB, so the live cap is ceil(8 / 0.5) = 16.
    for (int i = 0; i < 4; ++i) {
      Ops(&host, true, 512 * 1024);
      controller.Step();
      clock_us_ += 200000;
    }
    // The boundary deferred L0: K = n0 + ceil(f_hat) + 1 = 3 + 4 + 1.
    ASSERT_EQ(Lines("turn").size(), 1u);
    EXPECT_EQ(Number(Lines("turn")[0], "sent_k"), 8);
    // Within one file of due: raised by the flushes still expected (4 - 1).
    host.SetL0(7);
    Ops(&host, true, 512 * 1024);
    controller.Step();
    clock_us_ += 200000;
    // Then a raise past the live cap: the defer is broken.
    host.SetL0(15);
    Ops(&host, true, 512 * 1024);
    controller.Step();
    clock_us_ += 200000;
    EXPECT_FALSE(controller.fallback());
  }
  const auto topups = Lines("turn_topup");
  ASSERT_EQ(topups.size(), 1u);
  EXPECT_EQ(Number(topups[0], "level"), 0);
  EXPECT_EQ(Number(topups[0], "old"), 8);
  EXPECT_EQ(Number(topups[0], "new"), 11);
  const auto broken = Lines("defer_broken");
  ASSERT_EQ(broken.size(), 1u);
  EXPECT_EQ(Number(broken[0], "level"), 0);
  EXPECT_EQ(Text(broken[0], "reason"), "bounds");
  // The top-up reached RocksDB at its own poll.
  ASSERT_GE(host.applied.size(), 2u);
  EXPECT_EQ(host.applied[0].second, 8);
  EXPECT_EQ(host.applied[1].second, 11);
}

TEST_F(TurnTest, AWeightsFileOfTheOtherArchFallsBack) {
  WriteNet(weights(), BiasNet(1, /*arch=*/1, 1, Action::kCompact));
  FakeHost host;
  Tree(&host);
  Controller controller(&host, Config(), [this] { return clock_us_; });
  Run(&controller, &host, 4, /*writes=*/true);
  EXPECT_TRUE(controller.fallback());
  const auto fallback = Lines("fallback");
  ASSERT_EQ(fallback.size(), 1u);
  EXPECT_NE(Text(fallback[0], "reason").find("arch"), std::string::npos)
      << fallback[0];
  EXPECT_TRUE(Lines("turn").empty());
  EXPECT_EQ(host.Applies(), 0u);
}

TEST_F(TurnTest, TheVdnArmLoadsItsOwnNets) {
  WriteNet(weights(), BiasNet(1, /*arch=*/1, 1, Action::kExpand));
  FakeHost host;
  Tree(&host);
  {
    Controller controller(&host, Config({{"turn_arch", "\"vdn\""}}),
                          [this] { return clock_us_; });
    Run(&controller, &host, 4, /*writes=*/true);
    EXPECT_FALSE(controller.fallback());
  }
  const auto loaded = Lines("turn_weights");
  ASSERT_EQ(loaded.size(), 1u);
  EXPECT_EQ(Text(loaded[0], "arch"), "vdn");
  EXPECT_EQ(Number(loaded[0], "nets"), 5);
  EXPECT_EQ(Names(Lines("turn")[0], "action")[1], "expand");
}

TEST_F(TurnTest, ColdItHoldsAndTheDrainWritesTheFinalState) {
  FakeHost host;
  Tree(&host);
  {
    Controller controller(&host, Config(), [this] { return clock_us_; });
    Run(&controller, &host, 9, /*writes=*/true);
    host.SetDraining();
    Run(&controller, &host, 3, /*writes=*/true);
  }
  ASSERT_EQ(Lines("turn_weights_missing").size(), 1u);
  const auto turns = Lines("turn");
  ASSERT_EQ(turns.size(), 3u);
  for (size_t t = 0; t < 2; ++t) {
    for (const std::string& a : Names(turns[t], "action")) EXPECT_EQ(a, "hold");
    EXPECT_EQ(Number(turns[t], "set"), 0);
    EXPECT_EQ(Number(turns[t], "weights"), 0);
  }
  // The drain's line: the turn that ran into the drain, its state, no choice.
  const std::string& last = turns.back();
  EXPECT_EQ(Number(last, "final"), 1);
  EXPECT_EQ(Number(last, "op0"), 20000);
  EXPECT_EQ(Number(last, "op1"), 25000);
  EXPECT_TRUE(Has(last, "x"));
  EXPECT_TRUE(Has(last, "owed"));
  EXPECT_FALSE(Has(last, "action"));
  EXPECT_EQ(host.Applies(), 0u);
}

// turn_prior 1, cold (no net: every score 0): L0's greedy choice is the
// October L0 formula's cheapest move over the forecast window, logged with
// its prior and spread 1; the net's scores stay 0. Per step 1,000 probes at
// every level, 10 false positives (1%). Writes (1,500 of 2,500 per step, a
// 1 MiB flush): K* ~ 15, so L0 expands from 4 to 6 and on. Reads (2,400 of
// 2,500, 100 writes, a 1 MiB flush): g(K) = 327.68 / K + 52.8 K per
// operation (u = 40.96 B, m_1 C_1 = 8 MiB, a Get's L0 file 100 + 0.01 x 1000),
// K* = 2.49: from 4 compact (to 3), then at 3 both moves cost more, so hold.
// Off: no prior, L0 holds.
TEST_F(TurnTest, TheL0PriorStartsL0FromTheFormula) {
  const auto probes = [](FakeHost* host) {
    std::lock_guard<std::mutex> lock(host->mu);
    for (RLLevelReadCounts& r : host->reads) {
      r.probes += 1000;
      r.filter_passes += 10;
    }
  };
  const auto run = [&](const std::string& config, bool writes) {
    FakeHost host;
    Tree(&host);
    Controller controller(&host, config, [this] { return clock_us_; });
    for (int i = 0; i < 9; ++i) {
      if (writes) {
        Ops(&host, true);
      } else {
        host.AddOps(2400, 100);
        host.Job(FakeHost::Flush(1024 * 1024));
      }
      probes(&host);
      controller.Step();
      clock_us_ += 200000;
    }
  };
  run(Config({{"turn_prior", "1"}}), true);
  auto turns = Lines("turn");
  ASSERT_GE(turns.size(), 2u);
  for (const std::string& line : turns) {
    const std::vector<double> prior = Array(line, "prior");
    ASSERT_EQ(prior.size(), 4u) << line;
    EXPECT_EQ(prior[0], 0);
    EXPECT_EQ(prior[2], 0);
    EXPECT_LT(prior[3], 0) << line;   // expand cheaper
    EXPECT_GT(prior[1], 0) << line;   // compact dearer
    EXPECT_EQ(Number(line, "prior_spread"), 1);
    EXPECT_EQ(Names(line, "greedy")[0], "expand") << line;
    for (double score : Array(line, "scores")) EXPECT_EQ(score, 0);
  }

  std::remove((dir_ + "/decisions.jsonl").c_str());
  run(Config({{"turn_prior", "1"}}), false);
  turns = Lines("turn");
  ASSERT_GE(turns.size(), 2u);
  const auto g = [](double K) {
    return (8.0 * 1024 * 1024 + 50) * 40.96 / (K * 1024 * 1024) + 52.8 * K;
  };
  std::vector<double> prior = Array(turns[0], "prior");
  ASSERT_EQ(prior.size(), 4u) << turns[0];
  EXPECT_EQ(Number(turns[0], "rung_k"), 4);
  EXPECT_NEAR(prior[1], 10000 * (g(3) - g(4)), 1e-6 * 10000 * g(4));
  EXPECT_NEAR(prior[3], 10000 * (g(6) - g(4)), 1e-6 * 10000 * g(4));
  EXPECT_LT(prior[1], 0);   // compact cheaper
  EXPECT_GT(prior[3], 0);   // expand dearer
  EXPECT_EQ(Names(turns[0], "greedy")[0], "compact");
  for (size_t t = 1; t < turns.size(); ++t) {
    prior = Array(turns[t], "prior");
    EXPECT_EQ(Number(turns[t], "rung_k"), 3) << turns[t];
    EXPECT_NEAR(prior[1], 10000 * (g(2) - g(3)), 1e-6 * 10000 * g(3));
    EXPECT_GT(prior[1], 0) << turns[t];   // at K* ~ 2.5 both moves cost more
    EXPECT_GT(prior[3], 0) << turns[t];
    EXPECT_EQ(Names(turns[t], "greedy")[0], "hold") << turns[t];
  }

  std::remove((dir_ + "/decisions.jsonl").c_str());
  run(Config(), true);
  turns = Lines("turn");
  ASSERT_GE(turns.size(), 2u);
  for (const std::string& line : turns) {
    EXPECT_NE(line.find("\"prior\":null"), std::string::npos) << line;
    EXPECT_EQ(Names(line, "greedy")[0], "hold") << line;
  }
}

// The L0 bill's and the compact floor's flags: off unless set, each 0 or 1.
TEST_F(TurnTest, TheL0BillAndCompactFloorFlagsParse) {
  rlc::Config c;
  std::string error;
  ASSERT_TRUE(LoadConfig(Config(), &c, &error)) << error;
  EXPECT_FALSE(c.turn.l0_bill);
  EXPECT_FALSE(c.turn.compact_floor);
  ASSERT_TRUE(LoadConfig(Config({{"turn_l0_bill", "1"}}), &c, &error)) << error;
  EXPECT_TRUE(c.turn.l0_bill);
  EXPECT_FALSE(c.turn.compact_floor);
  ASSERT_TRUE(LoadConfig(Config({{"turn_compact_floor", "1"}}), &c, &error))
      << error;
  EXPECT_FALSE(c.turn.l0_bill);
  EXPECT_TRUE(c.turn.compact_floor);
  for (const char* key : {"turn_l0_bill", "turn_compact_floor"}) {
    for (const char* bad : {"2", "-1", "0.5", "\"1\""}) {
      EXPECT_FALSE(LoadConfig(Config({{key, bad}}), &c, &error))
          << key << " = " << bad;
    }
  }
}

// turn_l0_bill 1: every turn line, the drain's too, carries "l0_read", L0's
// raw read counts over the turn it closes: the fork's eight counters at L0
// and L1's hidden steps; no deeper count. Off, no line carries it, and the
// lines are otherwise the same byte for byte.
TEST_F(TurnTest, TheL0ReadBlockRidesOnTurnLinesOnlyUnderItsFlag) {
  const auto reads = [](FakeHost* host) {
    std::lock_guard<std::mutex> lock(host->mu);
    RLLevelReadCounts& l0 = host->reads[0];
    l0.probes += 7;
    l0.filter_passes += 3;
    l0.filter_hits += 1;
    l0.seeks += 5;
    l0.get_reopens += 2;
    l0.iter_reopens += 1;
    l0.reopen_nanos += 100;
    l0.hidden_steps += 4;
    host->reads[1].hidden_steps += 6;
    host->reads[1].probes += 1000;        // L1's own: not in L0's block
    host->reads[2].hidden_steps += 1000;  // charged to L1: not L0's
  };
  const auto run = [&](const std::string& config) {
    std::remove((dir_ + "/decisions.jsonl").c_str());
    clock_us_ = 1000000;
    next_job_ = 10;
    FakeHost host;
    Tree(&host);
    {
      Controller controller(&host, config, [this] { return clock_us_; });
      for (int i = 0; i < 12; ++i) {
        if (i == 9) host.SetDraining();
        Ops(&host, true);
        reads(&host);
        controller.Step();
        clock_us_ += 200000;
      }
    }
    return Lines("turn");
  };
  const auto on = run(Config({{"turn_l0_bill", "1"}}));
  ASSERT_EQ(on.size(), 3u);
  EXPECT_EQ(Number(on.back(), "final"), 1);
  const std::pair<const char*, double> per_step[] = {
      {"probes", 7},       {"filter_passes", 3}, {"filter_hits", 1},
      {"seeks", 5},        {"get_reopens", 2},   {"iter_reopens", 1},
      {"reopen_nanos", 100}, {"hidden_steps", 4}, {"l1_hidden_steps", 6}};
  for (const std::string& line : on) {
    const std::string block = Object(line, "l0_read");
    ASSERT_FALSE(block.empty()) << line;
    const double steps = (Number(line, "op1") - Number(line, "op0")) / 2500;
    EXPECT_GT(steps, 0) << line;
    int keys = 0;
    for (const auto& c : per_step) {
      EXPECT_EQ(Number(block, c.first), c.second * steps) << c.first << ": " << block;
      ++keys;
    }
    EXPECT_EQ(std::count(block.begin(), block.end(), ':'), keys) << block;
  }
  const auto off = run(Config());
  ASSERT_EQ(off.size(), on.size());
  for (size_t t = 0; t < off.size(); ++t) {
    EXPECT_FALSE(Has(off[t], "l0_read")) << off[t];
    std::string stripped = on[t];
    const std::string block = ",\"l0_read\":" + Object(on[t], "l0_read");
    stripped.erase(stripped.find(block), block.size());
    EXPECT_EQ(stripped, off[t]);
  }
}

// level_reads (owner, 2026-11-10): required in turn mode as in every other
// (BaseConfig's 0), 1 accepted; turn mode refuses level_reads_ops (its
// window is the turn).
TEST_F(TurnTest, TheLevelReadsFlagParsesAndTurnModeRefusesAWindowLength) {
  rlc::Config c;
  std::string error;
  ASSERT_TRUE(LoadConfig(Config(), &c, &error)) << error;
  EXPECT_FALSE(c.level_reads);
  ASSERT_TRUE(LoadConfig(Config({{"level_reads", "1"}}), &c, &error)) << error;
  EXPECT_TRUE(c.level_reads);
  EXPECT_FALSE(LoadConfig(Config({{"level_reads", "1"}, {"level_reads_ops", "64000"}}),
                          &c, &error));
  EXPECT_NE(error.find("needs level_reads 1 in mode hold-only"), std::string::npos)
      << error;
  auto values = Values();
  values.erase("level_reads");
  ASSERT_TRUE(LoadConfig(WriteConfig(dir_, values), &c, &error)) << error;
  EXPECT_FALSE(c.level_reads);
}

// level_reads 1: every turn line, the drain's too, carries "level_reads",
// each level's eight read counters over the turn it closes, the window
// l0_read uses (with turn_l0_bill on too, L0's entries are l0_read's and
// L1's hidden steps its l1_hidden_steps). Logging only: the choices and the
// rest of every line are the same byte for byte with it on or off, and turn
// mode writes no line of its own for it.
TEST_F(TurnTest, TheLevelReadsBlockRidesOnTurnLinesOnlyUnderItsFlag) {
  // L1 compacts at every boundary, so the turns act and apply.
  WriteNet(weights(), BiasNet(1, 0, 1, Action::kCompact));
  const std::pair<const char*, uint64_t> factors[] = {
      {"probes", 1},       {"filter_passes", 2}, {"filter_hits", 3},
      {"seeks", 4},        {"get_reopens", 5},   {"iter_reopens", 6},
      {"reopen_nanos", 7000}, {"hidden_steps", 8}};
  const auto reads = [&](FakeHost* host) {
    std::lock_guard<std::mutex> lock(host->mu);
    for (size_t i = 0; i < host->reads.size(); ++i) {
      RLLevelReadCounts& r = host->reads[i];
      const uint64_t n = i + 1;
      r.probes += n * 1;
      r.filter_passes += n * 2;
      r.filter_hits += n * 3;
      r.seeks += n * 4;
      r.get_reopens += n * 5;
      r.iter_reopens += n * 6;
      r.reopen_nanos += n * 7000;
      r.hidden_steps += n * 8;
    }
  };
  const auto run = [&](const std::string& config) {
    std::remove((dir_ + "/decisions.jsonl").c_str());
    clock_us_ = 1000000;
    next_job_ = 10;
    FakeHost host;
    Tree(&host);
    {
      Controller controller(&host, config, [this] { return clock_us_; });
      for (int i = 0; i < 12; ++i) {
        if (i == 9) host.SetDraining();
        Ops(&host, true);
        reads(&host);
        controller.Step();
        clock_us_ += 200000;
      }
      EXPECT_FALSE(controller.fallback());
    }
    EXPECT_TRUE(Lines("level_reads").empty());
    return ReadLines(dir_ + "/decisions.jsonl");
  };
  const auto turns = [](const std::vector<std::string>& lines) {
    std::vector<std::string> out;
    for (const std::string& l : lines) {
      if (l.find("{\"type\":\"turn\"") == 0) out.push_back(l);
    }
    return out;
  };
  // A line less `key`'s block, with an apply's wall time (apply_us, the
  // real clock's) blanked, so two runs compare byte for byte.
  const auto strip = [](std::string line, const std::string& key) {
    const std::string block = ",\"" + key + "\":" + Object(line, key);
    const size_t at = line.find(block);
    if (!key.empty() && at != std::string::npos) line.erase(at, block.size());
    const size_t us = line.find("\"apply_us\":");
    if (us != std::string::npos) {
      const size_t start = us + 11;
      line.erase(start, line.find_first_not_of("0123456789", start) - start);
    }
    return line;
  };
  const auto off = run(Config());
  const auto on = run(Config({{"level_reads", "1"}}));
  const auto both = run(Config({{"level_reads", "1"}, {"turn_l0_bill", "1"}}));
  const auto bill = run(Config({{"turn_l0_bill", "1"}}));
  ASSERT_EQ(turns(on).size(), 3u);
  EXPECT_EQ(Number(turns(on).back(), "final"), 1);
  for (const std::string& line : turns(on)) {
    const std::string block = Object(line, "level_reads");
    ASSERT_FALSE(block.empty()) << line;
    const double steps = (Number(line, "op1") - Number(line, "op0")) / 2500;
    EXPECT_GT(steps, 0) << line;
    for (const auto& [name, factor] : factors) {
      const std::vector<double> counts = Array(block, name);
      ASSERT_EQ(counts.size(), 5u) << name << ": " << block;
      for (size_t i = 0; i < counts.size(); ++i) {
        EXPECT_EQ(counts[i], steps * factor * (i + 1)) << name << " " << i;
      }
    }
    EXPECT_EQ(std::count(block.begin(), block.end(), ':'), 8) << block;
  }
  // Off: no block, and on's lines less the block are off's, every other
  // line too (the applies, the weights' line), so the choices are the same.
  const auto stripped = [&](const std::vector<std::string>& lines,
                            const std::string& key) {
    std::vector<std::string> out;
    for (const std::string& l : lines) out.push_back(strip(l, key));
    return out;
  };
  for (const std::string& line : off) EXPECT_FALSE(Has(line, "level_reads")) << line;
  EXPECT_EQ(stripped(on, "level_reads"), stripped(off, ""));
  EXPECT_GT(std::count_if(off.begin(), off.end(), [](const std::string& l) {
              return l.find("{\"type\":\"apply\"") == 0;
            }),
            0);
  // With the L0 bill: L0's entries are l0_read's, L1's hidden steps its
  // l1_hidden_steps; less the block, the lines are the bill run's.
  EXPECT_EQ(stripped(both, "level_reads"), stripped(bill, ""));
  ASSERT_EQ(turns(both).size(), 3u);
  for (const std::string& line : turns(both)) {
    const std::string block = Object(line, "level_reads");
    const std::string l0 = Object(line, "l0_read");
    ASSERT_FALSE(l0.empty()) << line;
    for (const auto& c : factors) {
      EXPECT_EQ(Array(block, c.first).at(0), Number(l0, c.first)) << c.first;
    }
    EXPECT_EQ(Array(block, "hidden_steps").at(1), Number(l0, "l1_hidden_steps"));
  }
}

// turn_compact_floor 1: L0 pressing compact at every boundary (decay off, so
// the anchor stays where the presses leave it) walks down from K = 4 to the
// lowest rung, K = 2, where compact is then masked and L0 holds. Off,
// compact stays allowed there and is taken (it sends K = max(1, n0)).
TEST_F(TurnTest, TheCompactFloorMasksL0CompactAtTheLowestRung) {
  WriteNet(weights(), BiasNet(1, 0, 0, Action::kCompact));
  const auto run = [&](const std::string& config) {
    std::remove((dir_ + "/decisions.jsonl").c_str());
    FakeHost host;
    Tree(&host);
    {
      Controller controller(&host, config, [this] { return clock_us_; });
      Run(&controller, &host, 24, /*writes=*/true);
    }
    return Lines("turn");
  };
  for (const bool floor : {true, false}) {
    const auto turns = run(Config({{"turn_decay", "0"},
                                   {"turn_compact_floor", floor ? "1" : "0"}}));
    ASSERT_EQ(turns.size(), 6u);
    int at_floor = 0;
    for (const std::string& line : turns) {
      const std::vector<double> mask = L0Mask(line);
      ASSERT_EQ(mask.size(), 4u) << line;
      const bool lowest = Number(line, "rung_k") == 2;
      EXPECT_EQ(mask[1], floor && lowest ? 0 : 1) << line;
      EXPECT_EQ(Names(line, "action")[0], floor && lowest ? "hold" : "compact")
          << line;
      at_floor += lowest;
    }
    // 4 -> 3 -> 2: the last four boundaries are at the floor.
    EXPECT_EQ(Number(turns[0], "rung_k"), 4);
    EXPECT_EQ(Number(turns[1], "rung_k"), 3);
    EXPECT_EQ(at_floor, 4) << floor;
  }
}

// turn_compact_step (optional): off unless set, 0 or 1,
// and for the turn mode only.
TEST_F(TurnTest, TheCompactStepFlagParses) {
  rlc::Config c;
  std::string error;
  ASSERT_TRUE(LoadConfig(Config(), &c, &error)) << error;
  EXPECT_FALSE(c.turn.compact_step);
  ASSERT_TRUE(LoadConfig(Config({{"turn_compact_step", "0"}}), &c, &error))
      << error;
  EXPECT_FALSE(c.turn.compact_step);
  ASSERT_TRUE(LoadConfig(Config({{"turn_compact_step", "1"}}), &c, &error))
      << error;
  EXPECT_TRUE(c.turn.compact_step);
  EXPECT_FALSE(c.turn.compact_floor);
  for (const char* bad : {"2", "-1", "0.5", "\"1\""}) {
    EXPECT_FALSE(LoadConfig(Config({{"turn_compact_step", bad}}), &c, &error))
        << bad;
  }
}

// turn_compact_step 1: L0 pressing compact at every boundary walks down from
// K = 4 one rung a turn, 4 -> 3 -> 2, and every K sent is the rung's own: no
// one-turn K = max(1, n0), so K never leaves the ladder. At the lowest rung
// compact is masked and L0 holds. The start line records the flag. Off, the
// same presses send K = max(1, n0) (the compact-now override).
TEST_F(TurnTest, TheCompactStepMovesTheRungAndSendsNoOverride) {
  WriteNet(weights(), BiasNet(1, 0, 0, Action::kCompact));
  const auto run = [&](const std::string& config) {
    std::remove((dir_ + "/decisions.jsonl").c_str());
    FakeHost host;
    Tree(&host);
    {
      Controller controller(&host, config, [this] { return clock_us_; });
      Run(&controller, &host, 24, /*writes=*/true);
    }
    return Lines("turn");
  };
  const auto turns = run(Config({{"turn_decay", "0"}, {"turn_compact_step", "1"}}));
  ASSERT_EQ(turns.size(), 6u);
  const auto start = Lines("turn_start");
  ASSERT_EQ(start.size(), 1u);
  EXPECT_EQ(Number(start[0], "compact_step"), 1);
  const double want_rung[] = {4, 3, 2, 2, 2, 2};
  const double want_sent[] = {3, 2, 2, 2, 2, 2};
  for (size_t i = 0; i < turns.size(); ++i) {
    const std::string& line = turns[i];
    const std::vector<double> mask = L0Mask(line);
    ASSERT_EQ(mask.size(), 4u) << line;
    const bool lowest = want_rung[i] == 2;
    EXPECT_EQ(Number(line, "rung_k"), want_rung[i]) << line;
    EXPECT_EQ(mask[1], lowest ? 0 : 1) << line;
    EXPECT_EQ(Names(line, "action")[0], lowest ? "hold" : "compact") << line;
    EXPECT_EQ(Number(line, "sent_k"), want_sent[i]) << line;
  }
  // Off: the first press sends K = max(1, n0), which the rung's K = 3 is not
  // unless L0 holds exactly three files.
  const auto off = run(Config({{"turn_decay", "0"}}));
  ASSERT_EQ(off.size(), 6u);
  EXPECT_EQ(Number(Lines("turn_start")[0], "compact_step"), 0);
  EXPECT_EQ(Names(off[0], "action")[0], "compact");
}

// turn_guard_added (optional): off unless set, 0 or 1, and for the turn mode
// only.
TEST_F(TurnTest, TheGuardAddedFlagParses) {
  rlc::Config c;
  std::string error;
  ASSERT_TRUE(LoadConfig(Config(), &c, &error)) << error;
  EXPECT_FALSE(c.turn.guard_added);
  ASSERT_TRUE(LoadConfig(Config({{"turn_guard_added", "0"}}), &c, &error))
      << error;
  EXPECT_FALSE(c.turn.guard_added);
  ASSERT_TRUE(LoadConfig(Config({{"turn_guard_added", "1"}}), &c, &error))
      << error;
  EXPECT_TRUE(c.turn.guard_added);
  EXPECT_FALSE(c.turn.compact_step);
  for (const char* bad : {"2", "-1", "0.5", "\"1\""}) {
    EXPECT_FALSE(LoadConfig(Config({{"turn_guard_added", bad}}), &c, &error))
        << bad;
  }
}

// turn_guard_added 1 on a tree deep in debt: L2 at 10x its target owes
// ~300 MiB, past a 64 MiB guard. Off, every compact press of L0 is blocked
// (the rung stays at K = 4, guard_blocked true). On, L0's step adds only the
// L0->L1 merge (~8 MiB) and K walks 4 -> 3 -> 2 as with a calm tree. The
// start line records the flag.
TEST_F(TurnTest, TheGuardOnAddedWorkLetsL0StepDownInADeepBacklog) {
  WriteNet(weights(), BiasNet(1, 0, 0, Action::kCompact));
  const auto run = [&](const char* added) {
    std::remove((dir_ + "/decisions.jsonl").c_str());
    FakeHost host;
    Tree(&host);
    host.SetLevel(2, 10.0);
    {
      Controller controller(&host,
                            Config({{"turn_decay", "0"},
                                    {"turn_compact_step", "1"},
                                    {"turn_guard_owed_bytes", "67108864"},
                                    {"turn_guard_added", added}}),
                            [this] { return clock_us_; });
      Run(&controller, &host, 24, /*writes=*/true);
    }
    return Lines("turn");
  };
  const auto blocked0 = [](const std::string& line) {
    return line.find("\"guard_blocked\":[1") != std::string::npos;  // JsonBools writes 1/0
  };
  const auto off = run("0");
  ASSERT_EQ(off.size(), 6u);
  EXPECT_EQ(Number(Lines("turn_start")[0], "guard_added"), 0);
  for (const std::string& line : off) {
    EXPECT_EQ(Names(line, "action")[0], "compact") << line;
    EXPECT_TRUE(blocked0(line)) << line;
    EXPECT_EQ(Number(line, "rung_k"), 4) << line;
    EXPECT_EQ(Number(line, "sent_k"), 4) << line;
  }
  const auto on = run("1");
  ASSERT_EQ(on.size(), 6u);
  EXPECT_EQ(Number(Lines("turn_start")[0], "guard_added"), 1);
  const double want_rung[] = {4, 3, 2, 2, 2, 2};
  const double want_sent[] = {3, 2, 2, 2, 2, 2};
  for (size_t i = 0; i < on.size(); ++i) {
    EXPECT_FALSE(blocked0(on[i])) << on[i];
    EXPECT_EQ(Number(on[i], "rung_k"), want_rung[i]) << on[i];
    EXPECT_EQ(Number(on[i], "sent_k"), want_sent[i]) << on[i];
  }
}

// turn_l0_explore_own (optional): off unless set, 0 or 1, 1 only with more
// than one acting level, and for the turn mode only.
TEST_F(TurnTest, TheL0ExploreOwnFlagParses) {
  rlc::Config c;
  std::string error;
  ASSERT_TRUE(LoadConfig(Config(), &c, &error)) << error;
  EXPECT_FALSE(c.turn.l0_explore_own);
  ASSERT_TRUE(LoadConfig(Config({{"turn_l0_explore_own", "0"}}), &c, &error))
      << error;
  EXPECT_FALSE(c.turn.l0_explore_own);
  ASSERT_TRUE(LoadConfig(Config({{"turn_l0_explore_own", "1"}}), &c, &error))
      << error;
  EXPECT_TRUE(c.turn.l0_explore_own);
  EXPECT_FALSE(c.turn.guard_added);
  for (const char* bad : {"2", "-1", "0.5", "\"1\""}) {
    EXPECT_FALSE(LoadConfig(Config({{"turn_l0_explore_own", bad}}), &c, &error))
        << bad;
  }
  ASSERT_TRUE(LoadConfig(Config({{"turn_acting", "1"}, {"turn_l0_explore_own", "0"}}),
                         &c, &error))
      << error;
  EXPECT_FALSE(LoadConfig(Config({{"turn_acting", "1"}, {"turn_l0_explore_own", "1"}}),
                          &c, &error));
  EXPECT_NE(error.find("turn_l0_explore_own 1 needs turn_acting >= 2"),
            std::string::npos)
      << error;
  auto hold = BaseConfig(dir_);
  hold["turn_l0_explore_own"] = "1";
  EXPECT_FALSE(LoadConfig(WriteConfig(dir_, hold), &c, &error));
  EXPECT_NE(error.find("is for turn"), std::string::npos) << error;
}

// turn_l0_explore_own 1 in a run: on the same seed, L0 explores on the same
// turns and takes the same actions as a run where L0 is the only acting
// level, whatever the deeper levels draw; "explored" is the deep draw's
// level (never L0), "explored_l0" L0's coin, and the start line records the
// flag. Off, no line carries "explored_l0".
TEST_F(TurnTest, L0sOwnCoinMatchesAnL0OnlyRunBesideTheDeepDraw) {
  const auto run = [&](const char* acting, const char* own) {
    std::remove((dir_ + "/decisions.jsonl").c_str());
    FakeHost host;
    Tree(&host);
    std::map<std::string, std::string> changes = {
        {"turn_decay", "0"},
        {"turn_acting", acting},
        {"turn_explore_start", "0.4"},
        {"turn_explore_end", "0.4"}};
    if (own) changes["turn_l0_explore_own"] = own;
    {
      Controller controller(&host, Config(changes), [this] { return clock_us_; });
      Run(&controller, &host, 400, /*writes=*/true);
    }
    return std::make_pair(Lines("turn_start"), Lines("turn"));
  };
  const auto alone = run("1", nullptr);
  const auto own = run("5", "1");
  const auto shared = run("5", "0");
  ASSERT_EQ(alone.first.size(), 1u);
  EXPECT_EQ(Number(alone.first[0], "l0_explore_own"), 0);
  EXPECT_EQ(Number(own.first[0], "l0_explore_own"), 1);
  EXPECT_EQ(Number(shared.first[0], "l0_explore_own"), 0);
  ASSERT_EQ(own.second.size(), alone.second.size());
  ASSERT_GE(own.second.size(), 90u);
  int l0_n = 0, deep_n = 0, both = 0, shared_l0 = 0, shared_deep = 0;
  for (size_t i = 0; i < own.second.size(); ++i) {
    const std::string& a = alone.second[i];
    const std::string& o = own.second[i];
    const std::string& s = shared.second[i];
    EXPECT_FALSE(Has(a, "explored_l0")) << a;
    EXPECT_FALSE(Has(s, "explored_l0")) << s;
    if (Number(o, "final") == 1) continue;
    ASSERT_TRUE(Has(o, "explored_l0")) << o;
    const bool l0x = Number(o, "explored_l0") == 1;
    const int deep = static_cast<int>(Number(o, "explored"));
    EXPECT_EQ(l0x, Number(a, "explored") == 0) << i << "\n" << a << "\n" << o;
    EXPECT_EQ(Names(o, "action")[0], Names(a, "action")[0]) << i;
    EXPECT_EQ(L0Mask(o), L0Mask(a)) << i;
    EXPECT_NE(deep, 0) << o;
    EXPECT_GE(deep, -1) << o;
    EXPECT_LE(deep, 4) << o;
    l0_n += l0x;
    deep_n += deep > 0;
    both += l0x && deep > 0;
    shared_l0 += Number(s, "explored") == 0;
    shared_deep += Number(s, "explored") > 0;
  }
  // At 0.4 per coin over about 100 turns: L0 explores about 40 times on its
  // own coin, the deep levels about as often, and both on the same turn
  // about 16; the shared draw splits about 40 between L0 and the rest.
  EXPECT_GT(l0_n, 25);
  EXPECT_GT(deep_n, 25);
  EXPECT_GT(both, 5);
  EXPECT_LT(shared_l0, l0_n);
  EXPECT_GT(shared_deep, 0);
}

// turn_deep_explore_trained (optional): off unless set, 0 or 1, 1 only with
// more than one acting level and the VDN arm, and for the turn mode only.
TEST_F(TurnTest, TheDeepExploreTrainedFlagParses) {
  rlc::Config c;
  std::string error;
  const auto vdn = [&](std::map<std::string, std::string> changes) {
    changes["turn_arch"] = "\"vdn\"";
    return Config(changes);
  };
  ASSERT_TRUE(LoadConfig(vdn({}), &c, &error)) << error;
  EXPECT_FALSE(c.turn.deep_explore_trained);
  ASSERT_TRUE(LoadConfig(vdn({{"turn_deep_explore_trained", "0"}}), &c, &error))
      << error;
  EXPECT_FALSE(c.turn.deep_explore_trained);
  ASSERT_TRUE(LoadConfig(vdn({{"turn_deep_explore_trained", "1"}}), &c, &error))
      << error;
  EXPECT_TRUE(c.turn.deep_explore_trained);
  EXPECT_FALSE(c.turn.l0_explore_own);
  for (const char* bad : {"2", "-1", "0.5", "\"1\""}) {
    EXPECT_FALSE(
        LoadConfig(vdn({{"turn_deep_explore_trained", bad}}), &c, &error))
        << bad;
  }
  const char* why =
      "turn_deep_explore_trained 1 needs turn_acting >= 2 and turn_arch vdn";
  EXPECT_FALSE(
      LoadConfig(Config({{"turn_deep_explore_trained", "1"}}), &c, &error));
  EXPECT_NE(error.find(why), std::string::npos) << error;
  ASSERT_TRUE(LoadConfig(vdn({{"turn_acting", "1"},
                              {"turn_deep_explore_trained", "0"}}),
                         &c, &error))
      << error;
  EXPECT_FALSE(LoadConfig(vdn({{"turn_acting", "1"},
                               {"turn_deep_explore_trained", "1"}}),
                          &c, &error));
  EXPECT_NE(error.find(why), std::string::npos) << error;
  auto hold = BaseConfig(dir_);
  hold["turn_deep_explore_trained"] = "1";
  EXPECT_FALSE(LoadConfig(WriteConfig(dir_, hold), &c, &error));
  EXPECT_NE(error.find("is for turn"), std::string::npos) << error;
}

// turn_hold_ref (optional): off unless set, 0 or 1, 1 only with the VDN arm
// (any number of acting levels, L0 alone included), and for the turn mode
// only.
TEST_F(TurnTest, TheHoldRefFlagParses) {
  rlc::Config c;
  std::string error;
  const auto vdn = [&](std::map<std::string, std::string> changes) {
    changes["turn_arch"] = "\"vdn\"";
    return Config(changes);
  };
  ASSERT_TRUE(LoadConfig(vdn({}), &c, &error)) << error;
  EXPECT_FALSE(c.turn.hold_ref);
  ASSERT_TRUE(LoadConfig(vdn({{"turn_hold_ref", "0"}}), &c, &error)) << error;
  EXPECT_FALSE(c.turn.hold_ref);
  ASSERT_TRUE(LoadConfig(vdn({{"turn_hold_ref", "1"}}), &c, &error)) << error;
  EXPECT_TRUE(c.turn.hold_ref);
  EXPECT_FALSE(c.turn.deep_explore_trained);
  ASSERT_TRUE(LoadConfig(vdn({{"turn_acting", "1"}, {"turn_hold_ref", "1"}}),
                         &c, &error))
      << error;
  EXPECT_TRUE(c.turn.hold_ref);
  for (const char* bad : {"2", "-1", "0.5", "\"1\""}) {
    EXPECT_FALSE(LoadConfig(vdn({{"turn_hold_ref", bad}}), &c, &error)) << bad;
  }
  ASSERT_TRUE(LoadConfig(Config({{"turn_hold_ref", "0"}}), &c, &error)) << error;
  EXPECT_FALSE(LoadConfig(Config({{"turn_hold_ref", "1"}}), &c, &error));
  EXPECT_NE(error.find("turn_hold_ref 1 needs turn_arch vdn"), std::string::npos)
      << error;
  auto hold = BaseConfig(dir_);
  hold["turn_hold_ref"] = "1";
  EXPECT_FALSE(LoadConfig(WriteConfig(dir_, hold), &c, &error));
  EXPECT_NE(error.find("is for turn"), std::string::npos) << error;
}

// turn_hold_ref 1 in a run (VDN, no random tries): a net whose hold is a hair
// below 0 at every level and whose other moves were never trained (output 0).
// Off, every logged untried move scores 0 and the greedy picks go to the first
// allowed move; on, every untried move scores hold's value, every level holds
// at every turn, and the start line says so.
TEST_F(TurnTest, HoldRefKeepsUntriedMovesAtHoldsValueInARun) {
  TurnNet net = BiasNet(1, /*arch=*/1, -1, Action::kHold);
  for (TurnNet::Net& n : net.nets) n.layers.back().b[0] = -0.004;
  const auto run = [&](const char* flag) {
    std::remove((dir_ + "/decisions.jsonl").c_str());
    std::remove(weights().c_str());
    WriteNet(weights(), net);
    FakeHost host;
    Tree(&host);
    std::map<std::string, std::string> changes = {
        {"turn_decay", "0"},
        {"turn_arch", "\"vdn\""},
        {"turn_explore_start", "0"},
        {"turn_explore_end", "0"}};
    if (flag != nullptr) changes["turn_hold_ref"] = flag;
    {
      Controller controller(&host, Config(changes), [this] { return clock_us_; });
      Run(&controller, &host, 400, /*writes=*/true);
      EXPECT_FALSE(controller.fallback());
    }
    return std::make_pair(Lines("turn_start"), Lines("turn"));
  };
  const auto on = run("1");
  const auto off = run(nullptr);
  ASSERT_EQ(on.first.size(), 1u);
  EXPECT_EQ(Number(on.first[0], "hold_ref"), 1);
  EXPECT_EQ(Number(off.first[0], "hold_ref"), 0);
  int judged = 0, off_moves = 0;
  for (const std::string& line : on.second) {
    if (Number(line, "final") == 1 || Number(line, "weights") < 1) continue;
    ++judged;
    for (const std::string& a : Names(line, "greedy")) EXPECT_EQ(a, "hold") << line;
    for (const std::string& a : Names(line, "action")) EXPECT_EQ(a, "hold") << line;
  }
  for (const std::string& line : off.second) {
    if (Number(line, "final") == 1 || Number(line, "weights") < 1) continue;
    for (const std::string& a : Names(line, "greedy")) off_moves += a != "hold";
  }
  EXPECT_GT(judged, 50);
  EXPECT_GT(off_moves, 50);
}

// turn_deep_explore_trained 1 in a run (VDN, L0's own coin, every coin at 0.9).
// No net: every deep level holds at every turn, each deep try drawn is
// dropped ("explore_dropped", never "explored"), and L0 explores exactly as
// without the flag. A net with only L1 trained: L1 explores, L2-L4 hold.
// Every level trained: the run is the run without the flag.
TEST_F(TurnTest, UntrainedDeepLevelsHoldUntilTheirOwnNetTrains) {
  const auto run = [&](const char* flag, const TurnNet* net) {
    std::remove((dir_ + "/decisions.jsonl").c_str());
    std::remove(weights().c_str());
    if (net != nullptr) WriteNet(weights(), *net);
    FakeHost host;
    Tree(&host);
    std::map<std::string, std::string> changes = {
        {"turn_decay", "0"},
        {"turn_arch", "\"vdn\""},
        {"turn_l0_explore_own", "1"},
        {"turn_explore_start", "0.9"},
        {"turn_explore_end", "0.9"}};
    if (flag != nullptr) changes["turn_deep_explore_trained"] = flag;
    {
      Controller controller(&host, Config(changes), [this] { return clock_us_; });
      Run(&controller, &host, 400, /*writes=*/true);
      EXPECT_FALSE(controller.fallback());
    }
    return std::make_pair(Lines("turn_start"), Lines("turn"));
  };
  const auto moves = [](const std::string& line, int level) {
    return Names(line, "action")[level] != "hold";
  };

  const auto cold = run("1", nullptr);
  const auto cold_off = run(nullptr, nullptr);
  ASSERT_EQ(cold.first.size(), 1u);
  EXPECT_EQ(Number(cold.first[0], "deep_explore_trained"), 1);
  EXPECT_EQ(Number(cold_off.first[0], "deep_explore_trained"), 0);
  ASSERT_EQ(cold.second.size(), cold_off.second.size());
  ASSERT_GE(cold.second.size(), 90u);
  int dropped = 0, off_deep = 0, l0_n = 0;
  for (size_t i = 0; i < cold.second.size(); ++i) {
    const std::string& on = cold.second[i];
    const std::string& off = cold_off.second[i];
    EXPECT_FALSE(Has(off, "net_trained")) << off;
    EXPECT_FALSE(Has(off, "explore_dropped")) << off;
    if (Number(on, "final") == 1) continue;
    for (int j = 1; j < kActing; ++j) {
      EXPECT_FALSE(moves(on, j)) << i << " " << on;
      dropped += Array(on, "explore_dropped")[j] == 1;
      off_deep += moves(off, j);
    }
    for (double t : Array(on, "net_trained")) EXPECT_EQ(t, 0) << on;
    EXPECT_EQ(Array(on, "explore_dropped")[0], 0) << on;
    EXPECT_LE(Number(on, "explored"), 0) << on;
    EXPECT_EQ(Number(on, "explored_l0"), Number(off, "explored_l0")) << i;
    EXPECT_EQ(Names(on, "action")[0], Names(off, "action")[0]) << i;
    l0_n += Number(on, "explored_l0") == 1;
  }
  EXPECT_GT(dropped, 25);
  EXPECT_GT(off_deep, 25);
  EXPECT_GT(l0_n, 50);

  const TurnNet l1 = BiasNet(1, /*arch=*/1, 1, Action::kHold);
  const auto one = run("1", &l1);
  int l1_moves = 0;
  for (const std::string& on : one.second) {
    if (Number(on, "final") == 1) continue;
    std::vector<double> trained = Array(on, "net_trained");
    ASSERT_GE(trained.size(), static_cast<size_t>(kActing)) << on;
    trained.resize(kActing);
    EXPECT_EQ(trained, (std::vector<double>{0, 1, 0, 0, 0})) << on;
    for (int j = 2; j < kActing; ++j) EXPECT_FALSE(moves(on, j)) << on;
    if (moves(on, 1)) {
      ++l1_moves;
      EXPECT_EQ(Number(on, "explored"), 1) << on;
    }
  }
  EXPECT_GT(l1_moves, 5);

  // Every level trained (hold preferred by a hair): the flag changes nothing.
  TurnNet all = BiasNet(2, /*arch=*/1, -1, Action::kHold);
  for (TurnNet::Net& n : all.nets) n.layers.back().b[0] = 1e-9;
  const auto on = run("1", &all);
  const auto off = run(nullptr, &all);
  ASSERT_EQ(on.second.size(), off.second.size());
  int deep_n = 0;
  for (size_t i = 0; i < on.second.size(); ++i) {
    if (Number(on.second[i], "final") == 1) continue;
    ASSERT_TRUE(Has(on.second[i], "explore_dropped")) << on.second[i];
    for (double d : Array(on.second[i], "explore_dropped")) EXPECT_EQ(d, 0);
    std::vector<double> trained = Array(on.second[i], "net_trained");
    trained.resize(kActing);
    EXPECT_EQ(trained, std::vector<double>(kActing, 1)) << on.second[i];
    for (const char* key : {"action", "explored_slow"}) {
      EXPECT_EQ(Body(on.second[i], key), Body(off.second[i], key)) << i;
    }
    EXPECT_EQ(Number(on.second[i], "explored"), Number(off.second[i], "explored"));
    EXPECT_EQ(Number(on.second[i], "explored_l0"),
              Number(off.second[i], "explored_l0"));
    deep_n += Number(on.second[i], "explored") > 0;
  }
  EXPECT_GT(deep_n, 50);
}

// turn_periods (the level clock): optional; one whole period per acting
// level, L0's 1; needs turn_decay 0 and turn_slow_explore_decisions.
TEST_F(TurnTest, TurnPeriodsAreParsedAndChecked) {
  rlc::Config c;
  std::string error;
  ASSERT_TRUE(LoadConfig(Config(), &c, &error)) << error;
  EXPECT_TRUE(c.turn.periods.empty());
  EXPECT_EQ(c.turn.slow_explore_decisions, 0);
  const std::map<std::string, std::string> good = {
      {"turn_decay", "0"}, {"turn_acting", "3"},
      {"turn_periods", "\"1:16:64\""}, {"turn_slow_explore_decisions", "12"}};
  ASSERT_TRUE(LoadConfig(Config(good), &c, &error)) << error;
  EXPECT_EQ(c.turn.periods, (std::vector<int>{1, 16, 64}));
  EXPECT_EQ(c.turn.slow_explore_decisions, 12);
  auto with = [&](std::map<std::string, std::string> changes) {
    std::map<std::string, std::string> all = good;
    for (const auto& kv : changes) all[kv.first] = kv.second;
    return Config(all);
  };
  ASSERT_TRUE(LoadConfig(with({{"turn_periods", "\"1:0:64\""}}), &c, &error))
      << error;  // 0: the level never decides
  EXPECT_EQ(c.turn.periods, (std::vector<int>{1, 0, 64}));
  for (const char* bad : {"\"1:16\"", "\"1:16:64:64\"", "\"2:16:64\"",
                          "\"1:x:64\"", "\"1:-4:64\"", "\"1:1.5:64\"", "\"\"",
                          "16"}) {
    EXPECT_FALSE(LoadConfig(with({{"turn_periods", bad}}), &c, &error)) << bad;
  }
  EXPECT_FALSE(LoadConfig(with({{"turn_decay", "1"}}), &c, &error));
  EXPECT_FALSE(LoadConfig(with({{"turn_slow_explore_decisions", "0"}}), &c, &error));
  // Each key needs the other.
  EXPECT_FALSE(LoadConfig(Config({{"turn_decay", "0"}, {"turn_acting", "3"},
                                  {"turn_periods", "\"1:16:64\""}}),
                          &c, &error));
  EXPECT_FALSE(LoadConfig(Config({{"turn_slow_explore_decisions", "12"}}), &c,
                          &error));
}

// A clocked run: every turn line carries "decided" and, unless it is the
// drain's, "explored_slow"; a level that does not decide logs the hold-only
// mask and holds. Without turn_periods no line carries either.
TEST_F(TurnTest, TheLevelClockHoldsSlowLevelsBetweenDecisions) {
  const auto run = [&](const std::string& config) {
    std::remove((dir_ + "/decisions.jsonl").c_str());
    FakeHost host;
    Tree(&host);
    {
      Controller controller(&host, config, [this] { return clock_us_; });
      Run(&controller, &host, 48, /*writes=*/true);
    }
    return Lines("turn");
  };
  const auto plain = run(Config({{"turn_decay", "0"}}));
  ASSERT_FALSE(plain.empty());
  for (const std::string& line : plain) {
    EXPECT_EQ(line.find("\"decided\""), std::string::npos) << line;
    EXPECT_EQ(line.find("\"explored_slow\""), std::string::npos) << line;
  }
  const auto turns = run(Config({{"turn_decay", "0"},
                                 {"turn_acting", "3"},
                                 {"turn_periods", "\"1:2:4\""},
                                 {"turn_slow_explore_decisions", "4"}}));
  ASSERT_GE(turns.size(), 8u);
  int l1_decisions = 0, l2_decisions = 0;
  for (const std::string& line : turns) {
    const uint64_t t = static_cast<uint64_t>(Number(line, "t"));
    const bool d1 = t % 2 == 1, d2 = t % 4 == 3;  // phases 3/4 of the period
    const std::string want = std::string("\"decided\":[1,") + (d1 ? "1" : "0") +
                             "," + (d2 ? "1" : "0");
    EXPECT_NE(line.find(want), std::string::npos) << line;
    l1_decisions += d1;
    l2_decisions += d2;
    const size_t at = line.find("\"masks\":[[");
    ASSERT_NE(at, std::string::npos) << line;
    const size_t l1 = line.find("],[", at) + 3;
    const size_t l2 = line.find("],[", l1) + 3;
    if (!d1) {
      EXPECT_EQ(line.compare(l1, 7, "1,0,0,0"), 0) << line;
    }
    if (!d2) {
      EXPECT_EQ(line.compare(l2, 7, "1,0,0,0"), 0) << line;
    }
    // A slow level never has defer (the third flag).
    EXPECT_EQ(line[l1 + 4], '0') << line;
    EXPECT_EQ(line[l2 + 4], '0') << line;
    if (Number(line, "final") == 1) continue;
    EXPECT_NE(line.find("\"explored_slow\":["), std::string::npos) << line;
    const std::vector<std::string> action = Names(line, "action");
    ASSERT_GE(action.size(), 3u) << line;
    if (!d1) {
      EXPECT_EQ(action[1], "hold") << line;
    }
    if (!d2) {
      EXPECT_EQ(action[2], "hold") << line;
    }
  }
  EXPECT_GT(l1_decisions, 2);
  EXPECT_GT(l2_decisions, 1);
}

// The turn arm's config as plugin_config.py composes it from the shipped
// settings (scripts/dbbench_pipeline/tests/test_plugin_config.py writes it):
// the composer and the plugin stay in lockstep.
TEST(TurnConfigFixture, TheComposedTurnConfigIsAccepted) {
  Config c;
  std::string error;
  ASSERT_TRUE(LoadConfig(std::string(RL_CONTROLLER_FIXTURES) + "/turn_config.json",
                         &c, &error))
      << error;
  EXPECT_EQ(c.mode, Mode::kTurn);
  EXPECT_EQ(c.turn.arch, 0);
  EXPECT_DOUBLE_EQ(c.turn.turn_ops, 64000);
  EXPECT_EQ(c.turn.acting, 5);
  EXPECT_EQ(c.turn.k_rungs, (std::vector<double>{2, 3, 4, 6, 8}));
  // The pipeline's default L0 triggers: compaction 4, slowdown 20.
  EXPECT_TRUE(CheckConfigAgainstHost(c, 4, 20, &error)) << error;
}

// The golden files of rl_agent/tests/test_turn_weights.py: weights of both
// arms and, per case, the inputs and the scores its forward pass computes.
TEST(TurnGolden, ScoresMatchThePythonForwardPass) {
  const std::string dir = RL_CONTROLLER_FIXTURES;
  std::ifstream cases(dir + "/turn_golden.txt");
  ASSERT_TRUE(cases.good());
  int checked = 0;
  for (std::string line; std::getline(cases, line);) {
    std::istringstream in(line);
    std::string arch_name, token;
    size_t n = 0;
    in >> arch_name >> n;
    const int arch = arch_name == "vdn" ? 1 : 0;
    std::vector<double> x(n);
    for (double& v : x) {
      in >> token;
      v = token == "nan" ? NAN : std::stod(token);
    }
    in >> token;
    ASSERT_EQ(token, "|");
    TurnNet net;
    std::string error;
    ASSERT_EQ(LoadTurnNet(dir + "/turn_golden_" + arch_name + ".bin", arch,
                          kActing, &net, &error),
              TurnLoad::kOk)
        << error;
    EXPECT_DOUBLE_EQ(net.spread, 2.5);  // the reward spread rides along
    const auto scores = TurnScores(&net, x, kActing);
    for (int level = 0; level < kActing; ++level) {
      for (int a = 0; a < kNumActions; ++a) {
        double want = 0;
        ASSERT_TRUE(static_cast<bool>(in >> want));
        EXPECT_NEAR(scores[level][a], want, 1e-9 * (1 + std::fabs(want)))
            << arch_name << " level " << level << " action " << a;
      }
    }
    ++checked;
  }
  EXPECT_EQ(checked, 6);
}

// turn_heads: optional, a whole number in [1, 64]; above 1 it needs the VDN
// arm with a level below L0, the level clock, L0's own coin, no
// turn_deep_explore_trained, and turn_head_turns; turn_head_agree is an
// optional share. The two others need heads above 1; other modes refuse all.
TEST_F(TurnTest, TheHeadsKeysParse) {
  rlc::Config c;
  std::string error;
  const std::map<std::string, std::string> good = {
      {"turn_decay", "0"},           {"turn_arch", "\"vdn\""},
      {"turn_acting", "3"},          {"turn_periods", "\"1:4:4\""},
      {"turn_slow_explore_decisions", "4"}, {"turn_l0_explore_own", "1"},
      {"turn_heads", "8"},           {"turn_head_turns", "32"}};
  auto with = [&](std::map<std::string, std::string> changes,
                  std::vector<std::string> drop = {}) {
    std::map<std::string, std::string> all = good;
    for (const auto& kv : changes) all[kv.first] = kv.second;
    for (const auto& key : drop) all.erase(key);
    return Config(all);
  };
  ASSERT_TRUE(LoadConfig(with({}), &c, &error)) << error;
  EXPECT_EQ(c.turn.heads, 8);
  EXPECT_EQ(c.turn.head_turns, 32);
  EXPECT_EQ(c.turn.head_agree, 0);
  ASSERT_TRUE(LoadConfig(with({{"turn_head_agree", "0.75"}}), &c, &error)) << error;
  EXPECT_DOUBLE_EQ(c.turn.head_agree, 0.75);
  ASSERT_TRUE(LoadConfig(with({}, {"turn_heads", "turn_head_turns"}), &c, &error))
      << error;
  EXPECT_EQ(c.turn.heads, 1);
  ASSERT_TRUE(LoadConfig(with({{"turn_heads", "1"}}, {"turn_head_turns"}), &c, &error))
      << error;
  EXPECT_EQ(c.turn.heads, 1);
  for (const char* bad : {"0", "65", "1.5", "\"8\"", "-2"}) {
    EXPECT_FALSE(LoadConfig(with({{"turn_heads", bad}}), &c, &error)) << bad;
  }
  for (const char* bad : {"0", "1.5", "\"32\""}) {
    EXPECT_FALSE(LoadConfig(with({{"turn_head_turns", bad}}), &c, &error)) << bad;
  }
  for (const char* bad : {"-0.1", "1.5", "\"0.5\""}) {
    EXPECT_FALSE(LoadConfig(with({{"turn_head_agree", bad}}), &c, &error)) << bad;
  }
  const std::pair<std::map<std::string, std::string>, std::string> refused[] = {
      {{{"turn_arch", "\"factored\""}}, "turn_arch vdn"},
      {{{"turn_l0_explore_own", "0"}}, "turn_l0_explore_own 1"},
      {{{"turn_deep_explore_trained", "1"}}, "turn_deep_explore_trained must be 0"},
      {{{"turn_heads", "1"}}, "need turn_heads above 1"},
      {{{"turn_heads", "1"}, {"turn_head_agree", "0.5"}}, "need turn_heads above 1"}};
  for (const auto& [changes, why] : refused) {
    EXPECT_FALSE(LoadConfig(with(changes), &c, &error)) << why;
    EXPECT_NE(error.find(why), std::string::npos) << error;
  }
  EXPECT_FALSE(LoadConfig(with({}, {"turn_head_turns"}), &c, &error));
  EXPECT_FALSE(LoadConfig(with({}, {"turn_periods", "turn_slow_explore_decisions"}),
                          &c, &error));
  EXPECT_NE(error.find("turn_periods"), std::string::npos) << error;
  for (const char* key : {"turn_heads", "turn_head_turns", "turn_head_agree"}) {
    auto hold = BaseConfig(dir_);
    hold[key] = "1";
    EXPECT_FALSE(LoadConfig(WriteConfig(dir_, hold), &c, &error)) << key;
    EXPECT_NE(error.find("is for turn"), std::string::npos) << error;
  }
}

// A run with four heads per deep level (VDN, the clock 1:4:4:4:4, every coin
// at 0.9): head k of every deep level prefers action k. Each line names the
// active heads; a level's head changes only at its first line and at
// multiples of turn_head_turns; every deep level takes its active head's
// greedy action, never a random try, and sees more than one head; L0's coin
// and choice are those of the same run with one head; the same seed gives the
// same heads.
TEST_F(TurnTest, HeadsDriveTheDeepLevelsAndOnlyL0TakesTries) {
  const auto changes = [](bool heads) {
    std::map<std::string, std::string> c = {
        {"turn_decay", "0"},
        {"turn_arch", "\"vdn\""},
        {"turn_l0_explore_own", "1"},
        {"turn_periods", "\"1:4:4:4:4\""},
        {"turn_slow_explore_decisions", "4"},
        {"turn_explore_start", "0.9"},
        {"turn_explore_end", "0.9"}};
    if (heads) {
      c["turn_heads"] = "4";
      c["turn_head_turns"] = "8";
    }
    return c;
  };
  const auto run = [&](bool heads) {
    std::remove((dir_ + "/decisions.jsonl").c_str());
    std::remove(weights().c_str());
    WriteNet(weights(), heads ? HeadsBiasNet(1, 4,
                                             [](int level, int k) {
                                               std::array<double, 4> b{};
                                               if (level > 0) b[k] = 1;
                                               return b;
                                             })
                              : BiasNet(1, /*arch=*/1, -1, Action::kHold));
    FakeHost host;
    Tree(&host);
    {
      Controller controller(&host, Config(changes(heads)), [this] { return clock_us_; });
      Run(&controller, &host, 400, /*writes=*/true);
      EXPECT_FALSE(controller.fallback());
    }
    return std::make_pair(Lines("turn_start"), Lines("turn"));
  };
  const auto on = run(true);
  const auto again = run(true);
  const auto one = run(false);
  ASSERT_EQ(on.first.size(), 1u);
  EXPECT_EQ(Number(on.first[0], "heads"), 4);
  EXPECT_EQ(Number(on.first[0], "head_turns"), 8);
  EXPECT_FALSE(Has(one.first[0], "heads"));
  ASSERT_EQ(on.second.size(), one.second.size());
  ASSERT_EQ(on.second.size(), again.second.size());
  std::vector<double> prev;
  std::vector<std::set<int>> seen(kActing);
  int judged = 0, moves = 0;
  for (size_t i = 0; i < on.second.size(); ++i) {
    const std::string& line = on.second[i];
    EXPECT_FALSE(Has(one.second[i], "head")) << one.second[i];
    if (Number(line, "final") == 1) continue;
    const std::vector<double> head = Array(line, "head");
    ASSERT_EQ(head.size(), static_cast<size_t>(kActing)) << line;
    EXPECT_EQ(head, Array(again.second[i], "head")) << i;
    EXPECT_EQ(head[0], 0) << line;
    const uint64_t t = static_cast<uint64_t>(Number(line, "t"));
    if (!prev.empty() && head != prev) {
      EXPECT_EQ(t % 8, 0u) << line;
    }
    prev = head;
    for (const char* key : {"head_scores", "agree", "agree_blocked"}) {
      EXPECT_TRUE(Has(line, key)) << key << " " << line;
    }
    for (double e : Array(line, "explored_slow")) EXPECT_EQ(e, 0) << line;
    EXPECT_LE(Number(line, "explored"), 0) << line;
    EXPECT_EQ(Number(line, "explored_l0"), Number(one.second[i], "explored_l0")) << i;
    EXPECT_EQ(Names(line, "action")[0], Names(one.second[i], "action")[0]) << i;
    if (Number(line, "weights") < 1) continue;
    ++judged;
    const std::vector<std::string> action = Names(line, "action");
    const std::vector<std::string> greedy = Names(line, "greedy");
    const std::vector<std::vector<double>> masks = LevelMasks(line);
    ASSERT_GE(masks.size(), static_cast<size_t>(kActing)) << line;
    for (int j = 1; j < kActing; ++j) {
      const int k = static_cast<int>(head[j]);
      seen[j].insert(k);
      EXPECT_EQ(action[j], greedy[j]) << line;
      const std::string want =
          k > 0 && masks[j][k] == 1 ? ActionName(static_cast<Action>(k)) : "hold";
      EXPECT_EQ(greedy[j], want) << j << " " << line;
      moves += action[j] != "hold";
    }
  }
  EXPECT_GT(judged, 50);
  EXPECT_GT(moves, 10);
  for (int j = 1; j < kActing; ++j) EXPECT_GE(seen[j].size(), 2u) << j;
}

// The agreement rule in a run: L1's head 0 prefers expand, its three other
// heads prefer hold. With turn_head_agree 0.5, a decision on head 0 logs
// greedy expand, a share of 0.25 and a blocked move, and holds; off, the
// same decision expands and nothing is blocked.
TEST_F(TurnTest, TheAgreementRuleHoldsAMoveFewHeadsPrefer) {
  const auto run = [&](const char* agree) {
    std::remove((dir_ + "/decisions.jsonl").c_str());
    std::remove(weights().c_str());
    WriteNet(weights(), HeadsBiasNet(1, 4, [](int level, int k) {
               std::array<double, 4> b{};
               if (level == 1) b[3] = k == 0 ? 1 : -1;
               return b;
             }));
    FakeHost host;
    Tree(&host);
    std::map<std::string, std::string> changes = {
        {"turn_decay", "0"},
        {"turn_arch", "\"vdn\""},
        {"turn_l0_explore_own", "1"},
        {"turn_periods", "\"1:4:4:4:4\""},
        {"turn_slow_explore_decisions", "4"},
        {"turn_heads", "4"},
        {"turn_head_turns", "4"}};
    if (agree != nullptr) changes["turn_head_agree"] = agree;
    {
      Controller controller(&host, Config(changes), [this] { return clock_us_; });
      Run(&controller, &host, 400, /*writes=*/true);
      EXPECT_FALSE(controller.fallback());
    }
    return Lines("turn");
  };
  for (const char* agree : {"0.5", static_cast<const char*>(nullptr)}) {
    int on_head0 = 0;
    for (const std::string& line : run(agree)) {
      if (Number(line, "final") == 1 || Number(line, "weights") < 1) continue;
      const std::vector<double> blocked = Array(line, "agree_blocked");
      const std::vector<double> share = Array(line, "agree");
      const std::vector<std::string> greedy = Names(line, "greedy");
      const std::vector<std::string> action = Names(line, "action");
      ASSERT_GE(blocked.size(), 2u) << line;
      ASSERT_GE(share.size(), 2u) << line;
      for (size_t j = 2; j < blocked.size(); ++j) EXPECT_EQ(blocked[j], 0) << line;
      if (greedy[1] != "expand") {
        EXPECT_EQ(share[1], -1) << line;
        EXPECT_EQ(blocked[1], 0) << line;
        continue;
      }
      ++on_head0;
      EXPECT_EQ(Array(line, "head")[1], 0) << line;
      EXPECT_DOUBLE_EQ(share[1], 0.25) << line;
      EXPECT_EQ(action[1], agree != nullptr ? "hold" : "expand") << line;
      EXPECT_EQ(blocked[1], agree != nullptr ? 1 : 0) << line;
    }
    EXPECT_GT(on_head0, 2) << (agree != nullptr ? agree : "off");
  }
}

// The heads golden files of rl_agent/tests/test_turn_weights.py: weights with
// heads (acting 3, 3 heads, scored against hold) and, per case, the inputs
// and every head's scores its forward pass computes.
TEST(TurnGolden, HeadScoresMatchThePythonForwardPass) {
  const std::string dir = RL_CONTROLLER_FIXTURES;
  std::ifstream cases(dir + "/turn_golden_heads.txt");
  ASSERT_TRUE(cases.good());
  int checked = 0;
  for (std::string line; std::getline(cases, line);) {
    std::istringstream in(line);
    std::string token;
    int acting = 0, heads = 0, hold_ref = 0;
    size_t n = 0;
    in >> token >> acting >> heads >> hold_ref >> n;
    ASSERT_EQ(token, "heads");
    std::vector<double> x(n);
    for (double& v : x) {
      in >> token;
      v = token == "nan" ? NAN : std::stod(token);
    }
    in >> token;
    ASSERT_EQ(token, "|");
    TurnNet net;
    std::string error;
    ASSERT_EQ(LoadTurnNet(dir + "/turn_golden_heads.bin", 1, acting, &net, &error,
                          heads),
              TurnLoad::kOk)
        << error;
    const HeadScores all = TurnHeadScores(&net, x, acting, heads, hold_ref == 1);
    for (int level = 0; level < acting; ++level) {
      ASSERT_EQ(all[level].size(), static_cast<size_t>(level == 0 ? 1 : heads));
      for (const auto& head : all[level]) {
        for (int a = 0; a < kNumActions; ++a) {
          double want = 0;
          ASSERT_TRUE(static_cast<bool>(in >> want));
          EXPECT_NEAR(head[a], want, 1e-9 * (1 + std::fabs(want)))
              << "level " << level << " action " << a;
        }
      }
    }
    ++checked;
  }
  EXPECT_EQ(checked, 3);
}

// Stage 1 & 2 config parsing: turn_deep_clean_masks, turn_target_rungs,
// turn_deep_switch_margin, and their refusals in invalid combos & other modes.
TEST_F(TurnTest, CleanDeepMasksAndTargetRungsKeysParse) {
  rlc::Config c;
  std::string error;
  const std::map<std::string, std::string> good = {
      {"turn_decay", "0"},
      {"turn_arch", "\"vdn\""},
      {"turn_acting", "4"},
      {"turn_periods", "\"1:4:4:4\""},
      {"turn_slow_explore_decisions", "4"},
      {"turn_deep_clean_masks", "1"},
      {"turn_target_rungs", "1"},
      {"turn_deep_switch_margin", "0.25"}};
  auto with = [&](std::map<std::string, std::string> changes,
                  std::vector<std::string> drop = {}) {
    std::map<std::string, std::string> all = good;
    for (const auto& kv : changes) all[kv.first] = kv.second;
    for (const auto& key : drop) all.erase(key);
    return Config(all);
  };
  ASSERT_TRUE(LoadConfig(with({}), &c, &error)) << error;
  EXPECT_TRUE(c.turn.deep_clean_masks);
  EXPECT_TRUE(c.turn.target_rungs);
  EXPECT_DOUBLE_EQ(c.turn.deep_switch_margin, 0.25);

  ASSERT_TRUE(LoadConfig(with({}, {"turn_deep_clean_masks", "turn_target_rungs",
                                   "turn_deep_switch_margin"}),
                         &c, &error))
      << error;
  EXPECT_FALSE(c.turn.deep_clean_masks);
  EXPECT_FALSE(c.turn.target_rungs);
  EXPECT_DOUBLE_EQ(c.turn.deep_switch_margin, 0.0);

  for (const char* bad : {"2", "-1", "0.5", "\"1\""}) {
    EXPECT_FALSE(LoadConfig(with({{"turn_deep_clean_masks", bad}}), &c, &error)) << bad;
    EXPECT_FALSE(LoadConfig(with({{"turn_target_rungs", bad}}), &c, &error)) << bad;
  }
  for (const char* bad : {"-0.1", "\"0.1\""}) {
    EXPECT_FALSE(LoadConfig(with({{"turn_deep_switch_margin", bad}}), &c, &error)) << bad;
  }
  EXPECT_FALSE(LoadConfig(with({{"turn_target_rungs", "0"}}), &c, &error));
  EXPECT_FALSE(LoadConfig(with({{"turn_arch", "\"factored\""}}), &c, &error));
  EXPECT_FALSE(LoadConfig(with({{"turn_acting", "1"}, {"turn_periods", "\"1\""}}), &c, &error));
  EXPECT_FALSE(LoadConfig(with({{"turn_l0_explore_own", "1"},
                                {"turn_heads", "4"},
                                {"turn_head_turns", "8"}}),
                          &c, &error));
  EXPECT_FALSE(LoadConfig(with({}, {"turn_periods", "turn_slow_explore_decisions"}), &c, &error));
  for (const char* key : {"turn_deep_clean_masks", "turn_target_rungs",
                          "turn_deep_switch_margin"}) {
    auto hold = BaseConfig(dir_);
    hold[key] = "1";
    EXPECT_FALSE(LoadConfig(WriteConfig(dir_, hold), &c, &error)) << key;
    EXPECT_NE(error.find("is for turn"), std::string::npos) << error;
  }
}

// End-to-end plugin test for Stage 2 turn_target_rungs: loads RLTW0003, jumps
// L3 x1 -> x2 in 1 step, enforces turn_deep_switch_margin on L1, takes no deep
// eps-greedy tries, and fires no deep 1-turn overrides.
TEST_F(TurnTest, TargetRungsDrivesDeepLevelsDirectlyWithoutOverridesOrDeepTries) {
  TurnNet net;
  net.version = 1;
  net.arch = 1;
  net.acting = kActing;
  net.n_in = static_cast<uint32_t>(TurnFeatureNames(kActing).size());
  net.clip = 5.0;
  net.spread = 1.0;
  net.mean.assign(net.n_in, 0.0);
  net.scale.assign(net.n_in, 1.0);
  net.heads = 1;
  net.target_rungs = true;
  net.n_rungs = 5;
  TurnNet::Net l0;
  for (uint32_t j = 0; j < net.n_in; ++j) l0.view.push_back(static_cast<int32_t>(j));
  TurnNet::Layer lay;
  lay.out = 4;
  lay.in = net.n_in;
  lay.w.assign(static_cast<size_t>(4) * net.n_in, 0.0);
  lay.b.assign(4, 0.0);
  l0.layers = {lay};
  net.nets = {l0};
  for (int lv = 1; lv < kActing; ++lv) {
    TurnNet::DeepRungModel dm;
    dm.mean.assign(kNumSlowFeatures, 0.0);
    dm.scale.assign(kNumSlowFeatures, 1.0);
    dm.bias.assign(5, 0.0);
    dm.w.assign(5 * kNumSlowFeatures, 0.0);
    if (lv == 1) dm.bias[4] = 0.1;  // below margin 0.25 -> L1 holds
    if (lv == 2) dm.bias[0] = 2.0;  // above margin 0.25 -> L2 drops x1 -> x0.5
    if (lv == 3) dm.bias[4] = 2.0;  // above margin 0.25 -> L3 jumps x1 -> x2
    net.deep.push_back(dm);
  }
  WriteNet(weights(), net);

  FakeHost host;
  Tree(&host);
  const std::map<std::string, std::string> cfg = {
      {"turn_decay", "0"},
      {"turn_arch", "\"vdn\""},
      {"turn_l0_explore_own", "1"},
      {"turn_periods", "\"1:4:4:4:4\""},
      {"turn_slow_explore_decisions", "4"},
      {"turn_explore_start", "0.9"},
      {"turn_explore_end", "0.9"},
      {"turn_target_rungs", "1"},
      {"turn_deep_switch_margin", "0.25"}};
  {
    Controller controller(&host, Config(cfg), [this] { return clock_us_; });
    Run(&controller, &host, 60, /*writes=*/true);
    EXPECT_FALSE(controller.fallback());
  }
  const auto starts = Lines("turn_start");
  ASSERT_EQ(starts.size(), 1u);
  EXPECT_EQ(Number(starts[0], "target_rungs"), 1);
  EXPECT_DOUBLE_EQ(Number(starts[0], "deep_switch_margin"), 0.25);

  const auto turns = Lines("turn");
  ASSERT_GT(turns.size(), 8u);
  bool saw_l2_drop = false;
  bool saw_l3_jump = false;
  for (const std::string& line : turns) {
    EXPECT_TRUE(Has(line, "slow_x")) << line;
    EXPECT_TRUE(Has(line, "rung_masks")) << line;
    if (Number(line, "final") == 1) continue;
    EXPECT_TRUE(Has(line, "rung_scores")) << line;
    EXPECT_TRUE(Has(line, "target_rung")) << line;
    EXPECT_LE(Number(line, "explored"), 0) << line;
    for (double e : Array(line, "explored_slow")) EXPECT_EQ(e, 0) << line;
    const auto ovr = Array(line, "overridden");
    for (size_t j = 1; j < ovr.size(); ++j) EXPECT_EQ(ovr[j], 0) << line;
    // Logged 4-action masks must project rung_masks so every deep action is unmasked.
    const auto masks = Nested(line, "masks");
    const auto rmasks = Nested(line, "rung_masks");
    const auto rnow = Array(line, "rung_now");
    ASSERT_GE(masks.size(), 4u);
    ASSERT_GE(rmasks.size(), 4u);
    for (size_t j = 1; j < 4u; ++j) {
      const int rn = static_cast<int>(rnow[j]);
      bool can_down = false, can_up = false;
      for (size_t r = 0; r < rmasks[j].size(); ++r) {
        if (rmasks[j][r] == 0) continue;
        if (static_cast<int>(r) < rn) can_down = true;
        if (static_cast<int>(r) > rn) can_up = true;
      }
      EXPECT_EQ(masks[j][0], 1) << line;
      EXPECT_EQ(masks[j][1], can_down ? 1 : 0) << line;
      EXPECT_EQ(masks[j][2], 0) << line;
      EXPECT_EQ(masks[j][3], can_up ? 1 : 0) << line;
    }
    if (Number(line, "weights") >= 1) {
      const auto tr = Array(line, "target_rung");
      const auto sm = Array(line, "sent_m");
      ASSERT_GE(tr.size(), 4u);
      EXPECT_EQ(tr[1], 2);  // L1 blocked by margin 0.25 -> held x1
      if (tr[2] == 0 && rnow[2] > 0) {
        saw_l2_drop = true;
        EXPECT_EQ(masks[2][1], 1) << line;
      }
      if (tr[3] == 4) {
        saw_l3_jump = true;
        EXPECT_DOUBLE_EQ(sm[3], 2.0);
      }
    }
  }
  EXPECT_TRUE(saw_l2_drop);
  EXPECT_TRUE(saw_l3_jump);
}

// Golden C++/Python parity check for RLTW0003 (rl_agent/tests/test_turn_weights.py).
TEST(TurnGolden, RungScoresMatchThePythonForwardPass) {
  const std::string dir = RL_CONTROLLER_FIXTURES;
  std::ifstream cases(dir + "/turn_golden_rungs.txt");
  ASSERT_TRUE(cases.good());
  int checked = 0;
  for (std::string line; std::getline(cases, line);) {
    std::istringstream in(line);
    std::string token;
    int acting = 0, n_rungs = 0, hold_ref = 0;
    size_t n = 0;
    in >> token >> acting >> n_rungs >> hold_ref >> n;
    ASSERT_EQ(token, "rungs");
    std::vector<double> x(n);
    for (double& v : x) {
      in >> token;
      v = token == "nan" ? NAN : std::stod(token);
    }
    in >> token;
    ASSERT_EQ(token, ";");
    std::vector<std::array<double, kNumSlowFeatures>> slow_x(
        static_cast<size_t>(acting),
        std::array<double, kNumSlowFeatures>{0, 0, 0, 0, 0});
    for (int lv = 1; lv < acting; ++lv) {
      for (int f = 0; f < kNumSlowFeatures; ++f) {
        in >> token;
        slow_x[static_cast<size_t>(lv)][f] = token == "nan" ? NAN : std::stod(token);
      }
    }
    in >> token;
    ASSERT_EQ(token, "|");
    TurnNet net;
    std::string error;
    ASSERT_EQ(LoadTurnNet(dir + "/turn_golden_rungs.bin", 1, acting, &net,
                          &error, 1, /*target_rungs=*/true, n_rungs),
              TurnLoad::kOk)
        << error;
    const auto l0 = TurnScores(&net, x, acting, hold_ref == 1);
    for (int a = 0; a < kNumActions; ++a) {
      double want = 0;
      ASSERT_TRUE(static_cast<bool>(in >> want));
      EXPECT_NEAR(l0[0][a], want, 1e-9 * (1 + std::fabs(want))) << "L0 a=" << a;
    }
    in >> token;
    ASSERT_EQ(token, ";");
    const auto rs = TurnRungScores(&net, slow_x, acting, n_rungs);
    for (int lv = 1; lv < acting; ++lv) {
      ASSERT_EQ(rs[static_cast<size_t>(lv)].size(), static_cast<size_t>(n_rungs));
      for (int r = 0; r < n_rungs; ++r) {
        double want = 0;
        ASSERT_TRUE(static_cast<bool>(in >> want));
        EXPECT_NEAR(rs[static_cast<size_t>(lv)][static_cast<size_t>(r)], want,
                    1e-9 * (1 + std::fabs(want)))
            << "level " << lv << " rung " << r;
      }
    }
    ++checked;
  }
  EXPECT_EQ(checked, 3);
}

// turn_l0_target_rungs and turn_l0_switch_margin (config.cc): L0 alone or
// with the deep levels on target rungs; refused with a deep net, heads,
// decay, the prior, L0's old bill, factored, no clock, or in another mode.
TEST_F(TurnTest, L0TargetRungsKeysParse) {
  rlc::Config c;
  std::string error;
  const std::map<std::string, std::string> l0_only = {
      {"turn_decay", "0"},
      {"turn_arch", "\"vdn\""},
      {"turn_acting", "1"},
      {"turn_periods", "\"1\""},
      {"turn_slow_explore_decisions", "1"},
      {"turn_l0_target_rungs", "1"},
      {"turn_l0_switch_margin", "0.2"}};
  auto with = [&](std::map<std::string, std::string> base,
                  std::map<std::string, std::string> changes,
                  std::vector<std::string> drop = {}) {
    for (const auto& kv : changes) base[kv.first] = kv.second;
    for (const auto& key : drop) base.erase(key);
    return Config(base);
  };
  ASSERT_TRUE(LoadConfig(with(l0_only, {}), &c, &error)) << error;
  EXPECT_TRUE(c.turn.l0_target_rungs);
  EXPECT_FALSE(c.turn.target_rungs);
  EXPECT_DOUBLE_EQ(c.turn.l0_switch_margin, 0.2);
  ASSERT_TRUE(LoadConfig(with(l0_only, {}, {"turn_l0_switch_margin"}), &c, &error)) << error;
  EXPECT_DOUBLE_EQ(c.turn.l0_switch_margin, 0.0);

  std::map<std::string, std::string> unified = l0_only;
  unified["turn_acting"] = "4";
  unified["turn_periods"] = "\"1:4:8:8\"";
  unified["turn_slow_explore_decisions"] = "4";
  unified["turn_target_rungs"] = "1";
  unified["turn_deep_switch_margin"] = "0.2";
  unified["turn_l0_explore_own"] = "1";  // harmless: L0 holds in the coins' masks
  ASSERT_TRUE(LoadConfig(with(unified, {}), &c, &error)) << error;
  EXPECT_TRUE(c.turn.l0_target_rungs);
  EXPECT_TRUE(c.turn.target_rungs);

  ASSERT_TRUE(LoadConfig(with(l0_only, {}, {"turn_l0_target_rungs", "turn_l0_switch_margin"}),
                         &c, &error))
      << error;
  EXPECT_FALSE(c.turn.l0_target_rungs);

  for (const char* bad : {"2", "-1", "0.5", "\"1\""}) {
    EXPECT_FALSE(LoadConfig(with(l0_only, {{"turn_l0_target_rungs", bad}}), &c, &error)) << bad;
  }
  for (const char* bad : {"-0.1", "\"0.1\""}) {
    EXPECT_FALSE(LoadConfig(with(l0_only, {{"turn_l0_switch_margin", bad}}), &c, &error)) << bad;
  }
  const std::vector<std::map<std::string, std::string>> refused = {
      {{"turn_l0_target_rungs", "0"}},                       // margin without the switch
      {{"turn_arch", "\"factored\""}},
      {{"turn_decay", "1"}, {"turn_periods", "\"1\""}},
      {{"turn_prior", "1"}},
      {{"turn_l0_bill", "1"}},
      {{"turn_acting", "4"}, {"turn_periods", "\"1:4:8:8\""}},  // a deep net: refused
  };
  for (const auto& change : refused) {
    EXPECT_FALSE(LoadConfig(with(l0_only, change), &c, &error)) << change.begin()->first;
  }
  EXPECT_FALSE(LoadConfig(with(unified, {{"turn_target_rungs", "0"}}, {"turn_deep_switch_margin"}),
                          &c, &error));
  EXPECT_FALSE(LoadConfig(with(unified, {{"turn_heads", "4"}, {"turn_head_turns", "8"},
                                         {"turn_target_rungs", "0"}},
                               {"turn_deep_switch_margin"}),
                          &c, &error));
  EXPECT_FALSE(LoadConfig(with(l0_only, {}, {"turn_periods", "turn_slow_explore_decisions"}),
                          &c, &error));
  for (const char* key : {"turn_l0_target_rungs", "turn_l0_switch_margin"}) {
    auto hold = BaseConfig(dir_);
    hold[key] = "1";
    EXPECT_FALSE(LoadConfig(WriteConfig(dir_, hold), &c, &error)) << key;
    EXPECT_NE(error.find("is for turn"), std::string::npos) << error;
  }
}

// An RLTW0004 net (no nets) whose L0 biases favour `best` by `gain`, and, with
// acting >= 2, deep models that hold.
TurnNet L0RungsNet(int acting, int best, double gain) {
  TurnNet net;
  net.version = 1;
  net.arch = 1;
  net.acting = acting;
  net.n_in = static_cast<uint32_t>(TurnFeatureNames(acting).size());
  net.clip = 5.0;
  net.spread = 1.0;
  net.mean.assign(net.n_in, 0.0);
  net.scale.assign(net.n_in, 1.0);
  net.heads = 1;
  net.l0_target_rungs = true;
  net.n_k_rungs = 5;
  net.l0_bias.assign(5, 0.0);
  net.l0_bias[static_cast<size_t>(best)] = gain;
  if (acting >= 2) {
    net.target_rungs = true;
    net.n_rungs = 5;
    for (int lv = 1; lv < acting; ++lv) {
      TurnNet::DeepRungModel dm;
      dm.mean.assign(kNumSlowFeatures, 0.0);
      dm.scale.assign(kNumSlowFeatures, 1.0);
      dm.bias.assign(5, 0.0);
      dm.w.assign(5 * kNumSlowFeatures, 0.0);
      net.deep.push_back(dm);
    }
  }
  return net;
}

// End to end: an RLTW0004 file moves L0 straight to its best rung when the
// gain beats turn_l0_switch_margin, holds otherwise, and never takes a random
// try or a one-turn override, with exploration at 0.9.
TEST_F(TurnTest, L0TargetRungsJumpsL0DirectlyWithoutTriesOrOverrides) {
  for (const int acting : {1, 4}) {
    for (const double gain : {0.1, 1.0}) {
      SCOPED_TRACE("acting " + std::to_string(acting) + " gain " + std::to_string(gain));
      SetUp();
      WriteNet(weights(), L0RungsNet(acting, /*best=*/0, gain));  // K 2; native K 4 is rung 2
      FakeHost host;
      Tree(&host);
      std::map<std::string, std::string> cfg = {
          {"turn_decay", "0"},
          {"turn_arch", "\"vdn\""},
          {"turn_acting", std::to_string(acting)},
          {"turn_periods", acting == 1 ? "\"1\"" : "\"1:4:8:8\""},
          {"turn_slow_explore_decisions", acting == 1 ? "1" : "4"},
          {"turn_explore_start", "0.9"},
          {"turn_explore_end", "0.9"},
          {"turn_l0_target_rungs", "1"},
          {"turn_l0_switch_margin", "0.25"}};
      if (acting > 1) {
        cfg["turn_target_rungs"] = "1";
        cfg["turn_deep_switch_margin"] = "0.25";
        cfg["turn_l0_explore_own"] = "1";
      }
      {
        Controller controller(&host, Config(cfg), [this] { return clock_us_; });
        Run(&controller, &host, 40, /*writes=*/true);
        EXPECT_FALSE(controller.fallback());
      }
      const auto starts = Lines("turn_start");
      ASSERT_EQ(starts.size(), 1u);
      EXPECT_EQ(Number(starts[0], "l0_target_rungs"), 1);
      EXPECT_DOUBLE_EQ(Number(starts[0], "l0_switch_margin"), 0.25);
      const auto loaded = Lines("turn_weights");
      ASSERT_FALSE(loaded.empty());
      EXPECT_EQ(Number(loaded[0], "k_rungs"), 5);
      EXPECT_EQ(Number(loaded[0], "nets"), 0);
      EXPECT_EQ(Has(loaded[0], "rungs"), acting > 1);

      bool saw_jump = false;
      for (const std::string& line : Lines("turn")) {
        EXPECT_TRUE(Has(line, "rung_masks")) << line;
        EXPECT_EQ(Has(line, "slow_x"), acting > 1) << line;
        if (Number(line, "final") == 1) continue;
        EXPECT_LE(Number(line, "explored"), 0) << line;
        EXPECT_FALSE(Has(line, "explored_l0") && Number(line, "explored_l0") == 1) << line;
        EXPECT_EQ(Array(line, "overridden")[0], 0) << line;
        const auto rmasks = Nested(line, "rung_masks");
        const auto masks = Nested(line, "masks");
        const auto rnow = Array(line, "rung_now");
        const auto target = Array(line, "target_rung");
        ASSERT_EQ(rmasks[0].size(), 5u);
        // The logged L0 mask is rung_masks[0] projected onto the four actions.
        const int rn = static_cast<int>(rnow[0]);
        bool can_down = false, can_up = false;
        for (size_t r = 0; r < 5; ++r) {
          if (rmasks[0][r] == 0) continue;
          if (static_cast<int>(r) < rn) can_down = true;
          if (static_cast<int>(r) > rn) can_up = true;
        }
        EXPECT_EQ(masks[0], (std::vector<double>{1, can_down ? 1.0 : 0.0, 0, can_up ? 1.0 : 0.0}))
            << line;
        if (Number(line, "weights") < 1) {
          EXPECT_EQ(target[0], rnow[0]) << line;  // no net: hold
          continue;
        }
        if (gain < 0.25) {
          EXPECT_EQ(target[0], rnow[0]) << line;  // below the margin: hold
        } else if (rnow[0] != 0 && rmasks[0][0] == 1) {
          EXPECT_EQ(target[0], 0) << line;        // above it: straight to K 2
          EXPECT_EQ(Number(line, "sent_k"), 2) << line;
          saw_jump = true;
        }
      }
      EXPECT_EQ(saw_jump, gain > 0.25);
    }
  }
}

// Golden C++/Python parity for RLTW0004 (rl_agent/tests/test_turn_weights.py).
TEST(TurnGolden, L0RungScoresMatchThePython) {
  const std::string dir = RL_CONTROLLER_FIXTURES;
  std::ifstream cases(dir + "/turn_golden_l0_rungs.txt");
  ASSERT_TRUE(cases.good());
  int checked = 0;
  for (std::string line; std::getline(cases, line);) {
    std::istringstream in(line);
    std::string token, name;
    int acting = 0, n_k = 0, n_m = 0;
    in >> token >> name >> acting >> n_k >> n_m;
    ASSERT_EQ(token, "l0rungs");
    in >> token;
    ASSERT_EQ(token, ";");
    std::vector<std::array<double, kNumSlowFeatures>> slow_x(
        static_cast<size_t>(acting), std::array<double, kNumSlowFeatures>{0, 0, 0, 0, 0});
    for (int lv = 1; lv < acting; ++lv) {
      for (int f = 0; f < kNumSlowFeatures; ++f) {
        in >> token;
        slow_x[static_cast<size_t>(lv)][f] = token == "nan" ? NAN : std::stod(token);
      }
    }
    in >> token;
    ASSERT_EQ(token, "|");
    TurnNet net;
    std::string error;
    ASSERT_EQ(LoadTurnNet(dir + "/turn_golden_" + name + ".bin", 1, acting, &net, &error, 1,
                          /*target_rungs=*/n_m > 0, n_m, /*l0_target_rungs=*/true, n_k),
              TurnLoad::kOk)
        << error;
    EXPECT_TRUE(net.nets.empty());
    const auto rs = TurnRungScores(&net, slow_x, acting, n_m, n_k);
    for (int r = 0; r < n_k; ++r) {
      double want = 0;
      ASSERT_TRUE(static_cast<bool>(in >> want));
      EXPECT_NEAR(rs[0][static_cast<size_t>(r)], want, 1e-12 * (1 + std::fabs(want)));
    }
    in >> token;
    ASSERT_EQ(token, ";");
    for (int lv = 1; lv < acting; ++lv) {
      for (int r = 0; r < n_m; ++r) {
        double want = 0;
        ASSERT_TRUE(static_cast<bool>(in >> want));
        EXPECT_NEAR(rs[static_cast<size_t>(lv)][static_cast<size_t>(r)], want,
                    1e-9 * (1 + std::fabs(want)))
            << name << " level " << lv << " rung " << r;
      }
    }
    ++checked;
  }
  EXPECT_EQ(checked, 4);
}

}  // namespace
}  // namespace rlc
