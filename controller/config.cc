#include "config.h"

#include <cctype>
#include <climits>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <fstream>
#include <set>
#include <sstream>

#include "turn.h"

namespace rlc {

const double kForkMultiplierMin = 0.5;
const double kForkMultiplierMax = 2.0;

const char* const kRuleNames[5] = {"k0_tracking", "l0_early", "yield_slot",
                                   "garbage_hold", "neighbour_release"};

const char* const kStepTypeNames[kNumStepTypes] = {
    "probe", "block", "seek", "reopen", "step",
    "iblock", "memtable", "get0", "scan0", "put"};
const char* const kJobKindNames[kNumJobKinds] = {"flush", "l0", "deep",
                                                 "move"};

double Config::BasePrice(int type) const {
  switch (type) {
    case kProbe:
      return c_f;
    case kBlock:
      return c_blk;
    case kSeek:
      return c_sk;
    case kReopen:
      return c_open;
    default:
      break;
  }
  if (cost_model != 2) return 0;
  switch (type) {
    case kStep:
      return v2.c_st;
    case kIBlock:
      return v2.c_ib;
    case kMemtable:
      return v2.c_mt;
    case kGet0:
      return v2.c_get0;
    case kScan0:
      return v2.c_sc0;
    case kPut:
      return v2.c_put;
    default:
      return 0;
  }
}

double Config::JobPrice(int kind) const {
  return cost_model == 2 && kind >= 0 && kind < kNumJobKinds ? v2.job[kind]
                                                             : 0;
}

bool Config::HasRule(const std::string& name) const {
  for (const std::string& rule : rules) {
    if (rule == name) return true;
  }
  return false;
}

namespace {

bool IsDigit(char c) { return c >= '0' && c <= '9'; }

class Parser {
 public:
  Parser(const std::string& text, std::string* error)
      : s_(text), error_(error) {}

  bool Object(std::map<std::string, JsonValue>* out) {
    Space();
    if (!Eat('{')) return Fail("expected '{'");
    Space();
    if (Eat('}')) return End();
    for (;;) {
      std::string key;
      Space();
      if (!String(&key)) return false;
      Space();
      if (!Eat(':')) return Fail("expected ':' after \"" + key + "\"");
      Space();
      JsonValue value;
      if (Peek() == '"') {
        value.is_string = true;
        if (!String(&value.text)) return false;
      } else if (!Number(&value.number)) {
        return Fail("\"" + key + "\" must be a number or a string");
      }
      if (!out->emplace(key, value).second) {
        return Fail("duplicate key \"" + key + "\"");
      }
      Space();
      if (Eat(',')) continue;
      if (Eat('}')) return End();
      return Fail("expected ',' or '}'");
    }
  }

 private:
  char Peek() const { return pos_ < s_.size() ? s_[pos_] : '\0'; }
  bool Eat(char c) {
    if (Peek() != c) return false;
    ++pos_;
    return true;
  }
  void Space() {
    while (Peek() == ' ' || Peek() == '\t' || Peek() == '\n' ||
           Peek() == '\r') {
      ++pos_;
    }
  }
  bool Fail(const std::string& what) {
    *error_ = "config: " + what + " at offset " + std::to_string(pos_);
    return false;
  }
  bool End() {
    Space();
    return pos_ == s_.size() || Fail("trailing text");
  }

  bool String(std::string* out) {
    if (!Eat('"')) return Fail("expected a string");
    for (;;) {
      if (pos_ >= s_.size()) return Fail("unterminated string");
      const char c = s_[pos_++];
      if (c == '"') return true;
      const unsigned char byte = static_cast<unsigned char>(c);
      if (byte < 0x20 || byte == 0x7f)
        return Fail("control character in a string");
      if (byte >= 0x80) {
        if (!Utf8Sequence(byte, out)) return Fail("invalid UTF-8 in a string");
        continue;
      }
      if (c != '\\') {
        out->push_back(c);
        continue;
      }
      switch (pos_ < s_.size() ? s_[pos_++] : '\0') {
        case '"':
          out->push_back('"');
          break;
        case '\\':
          out->push_back('\\');
          break;
        case '/':
          out->push_back('/');
          break;
        case 'b':
          out->push_back('\b');
          break;
        case 'f':
          out->push_back('\f');
          break;
        case 'n':
          out->push_back('\n');
          break;
        case 'r':
          out->push_back('\r');
          break;
        case 't':
          out->push_back('\t');
          break;
        case 'u': {
          // Exactly four hex digits, printable ASCII only: no NUL or other
          // control character can reach a path.
          int code = 0;
          for (int i = 0; i < 4; ++i, ++pos_) {
            const char h = Peek();
            if (!std::isxdigit(static_cast<unsigned char>(h))) {
              return Fail("\\u needs four hex digits");
            }
            code =
                code * 16 + (IsDigit(h) ? h - '0' : std::tolower(h) - 'a' + 10);
          }
          if (code < 0x20 || code >= 0x7f) {
            return Fail("only printable ASCII \\u escapes are accepted");
          }
          out->push_back(static_cast<char>(code));
          break;
        }
        default:
          return Fail("bad escape");
      }
    }
  }

  // A multi-byte UTF-8 sequence whose lead byte was just read: well formed,
  // shortest form, no surrogates, at most U+10FFFF. Copied to out.
  bool Utf8Sequence(unsigned char lead, std::string* out) {
    int more = 0;
    uint32_t code = 0;
    if (lead >= 0xC2 && lead <= 0xDF) {
      more = 1;
      code = lead & 0x1F;
    } else if (lead >= 0xE0 && lead <= 0xEF) {
      more = 2;
      code = lead & 0x0F;
    } else if (lead >= 0xF0 && lead <= 0xF4) {
      more = 3;
      code = lead & 0x07;
    } else {
      return false;
    }
    out->push_back(static_cast<char>(lead));
    for (int i = 0; i < more; ++i) {
      const unsigned char next = static_cast<unsigned char>(Peek());
      if ((next & 0xC0) != 0x80) return false;
      code = (code << 6) | (next & 0x3F);
      out->push_back(static_cast<char>(next));
      ++pos_;
    }
    const uint32_t smallest[] = {0, 0x80, 0x800, 0x10000};
    return code >= smallest[more] && code <= 0x10FFFF &&
           (code < 0xD800 || code > 0xDFFF);
  }

  // JSON's number grammar exactly: no leading '+', no leading zeros, no
  // bare '.', no hex, inf or nan.
  bool Number(double* value) {
    const size_t start = pos_;
    Eat('-');
    if (!Eat('0')) {
      if (!IsDigit(Peek())) return false;
      while (IsDigit(Peek())) ++pos_;
    }
    if (Eat('.')) {
      if (!IsDigit(Peek())) return false;
      while (IsDigit(Peek())) ++pos_;
    }
    if (Peek() == 'e' || Peek() == 'E') {
      ++pos_;
      if (!Eat('+')) Eat('-');
      if (!IsDigit(Peek())) return false;
      while (IsDigit(Peek())) ++pos_;
    }
    const std::string token = s_.substr(start, pos_ - start);
    *value = std::strtod(token.c_str(), nullptr);
    return std::isfinite(*value);
  }

  const std::string& s_;
  std::string* error_;
  size_t pos_ = 0;
};

const std::set<std::string>& KnownKeys() {
  static const std::set<std::string> kKnown = {"m_min",
                                               "m_max",
                                               "k0_min",
                                               "k0_cap",
                                               "epsilon",
                                               "phi_min",
                                               "alpha",
                                               "kappa_d",
                                               "kappa_a",
                                               "mode",
                                               "rules",
                                               "rule_l0_early_read_ratio",
                                               "rule_release_fill",
                                               "rule_garbage_drop",
                                               "k",
                                               "b_max",
                                               "beta_w",
                                               "beta_r",
                                               "beta_s",
                                               "c_w",
                                               "c_f",
                                               "c_blk",
                                               "c_sk",
                                               "c_open",
                                               "c_s",
                                               "q_bar",
                                               "decision_log",
                                               "transition_log",
                                               "setoptions_min_interval_ms",
                                               "cost_model",
                                               "c_cr",
                                               "c_job_flush",
                                               "c_job_l0",
                                               "c_job_deep",
                                               "c_job_move",
                                               "c_st",
                                               "c_ib",
                                               "c_mt",
                                               "c_get0",
                                               "c_sc0",
                                               "c_put",
                                               "p_dev",
                                               "lambda",
                                               "n_win",
                                               "explore",
                                               "seed",
                                               "weights_path",
                                               "push_interval_ms",
                                               "weights_required",
                                               "window_ops",
                                               "ensemble",
                                               "vote_share",
                                               "settle_turnovers",
                                               "measure_turnovers",
                                               "min_decision_ops",
                                               "window_cycles",
                                               "window_min_ops",
                                               "min_effect",
                                               "deep_frozen",
                                               "k_trials",
                                               "trial_block_ops",
                                               "trial_min_blocks",
                                               "trial_max_blocks",
                                               "trial_rest_ops",
                                               "trial_recent",
                                               "f2_inputs",
                                               "apply_at_op",
                                               "apply_m",
                                               "apply_k0",
                                               "apply_schedule",
                                               "level_reads",
                                               "level_reads_ops",
                                               "turn_ops",
                                               "turn_acting",
                                               "turn_arch",
                                               "turn_kappa",
                                               "turn_decay",
                                               "turn_prior",
                                               "turn_l0_bill",
                                               "turn_compact_floor",
                                               "turn_compact_step",
                                               "turn_guard_added",
                                               "turn_l0_explore_own",
                                               "turn_deep_explore_trained",
                                               "turn_hold_ref",
                                               "turn_periods",
                                               "turn_slow_explore_decisions",
                                               "turn_heads",
                                               "turn_head_turns",
                                               "turn_head_agree",
                                               "turn_deep_clean_masks",
                                               "turn_target_rungs",
                                               "turn_deep_switch_margin",
                                               "turn_l0_target_rungs",
                                               "turn_l0_switch_margin",
                                               "turn_margin",
                                               "turn_sigma_max",
                                               "turn_glide_share",
                                               "turn_forecast_turns",
                                               "turn_guard_owed_bytes",
                                               "turn_guard_l0_flushes",
                                               "turn_safety_l0_flushes",
                                               "turn_safety_pending_bytes",
                                               "turn_k_defer_max",
                                               "turn_renew_band",
                                               "turn_max_topups",
                                               "turn_explore_start",
                                               "turn_explore_end",
                                               "turn_explore_turns",
                                               "turn_k_rungs",
                                               "turn_m_rungs"};
  static const std::set<std::string> kWithKappa = [] {
    std::set<std::string> keys = kKnown;
    for (const char* x : kStepTypeNames) {
      keys.insert(std::string("kappa_b_") + x);
      for (const char* kind : kJobKindNames) {
        keys.insert(std::string("kappa_j_") + x + "_" + kind);
      }
    }
    return keys;
  }();
  return kWithKappa;
}

class Reader {
 public:
  Reader(const std::map<std::string, JsonValue>& values, std::string* error)
      : values_(values), error_(error) {}

  bool Has(const char* key) const { return values_.count(key) > 0; }

  bool Number(const char* key, double* out) {
    const auto it = values_.find(key);
    if (it == values_.end())
      return Fail(std::string("missing \"") + key + "\"");
    if (it->second.is_string) {
      return Fail(std::string("\"") + key + "\" must be a number");
    }
    *out = it->second.number;
    return true;
  }

  bool Integer(const char* key, int* out) {
    double value = 0;
    if (!Number(key, &value)) return false;
    if (value != std::floor(value) || value < INT_MIN || value > INT_MAX) {
      return Fail(std::string("\"") + key + "\" must be an integer");
    }
    *out = static_cast<int>(value);
    return true;
  }

  bool String(const char* key, std::string* out) {
    const auto it = values_.find(key);
    if (it == values_.end())
      return Fail(std::string("missing \"") + key + "\"");
    if (!it->second.is_string) {
      return Fail(std::string("\"") + key + "\" must be a string");
    }
    *out = it->second.text;
    return true;
  }

  bool Check(bool ok, const std::string& what) { return ok || Fail(what); }

  bool Fail(const std::string& what) {
    *error_ = "config: " + what;
    return false;
  }

 private:
  const std::map<std::string, JsonValue>& values_;
  std::string* error_;
};

bool ParseRules(const std::string& text, std::vector<std::string>* rules,
                Reader* r) {
  // Split on every comma, so "a," and "a,,b" give an empty (unknown) name.
  size_t start = 0;
  for (;;) {
    const size_t comma = text.find(',', start);
    std::string item = text.substr(
        start, comma == std::string::npos ? std::string::npos : comma - start);
    const size_t first = item.find_first_not_of(' ');
    const size_t last = item.find_last_not_of(' ');
    item =
        first == std::string::npos ? "" : item.substr(first, last - first + 1);
    bool known = false;
    for (const char* name : kRuleNames) known = known || item == name;
    if (!known) return r->Fail("unknown rule \"" + item + "\" in \"rules\"");
    for (const std::string& seen : *rules) {
      if (seen == item) return r->Fail("rule \"" + item + "\" listed twice");
    }
    rules->push_back(item);
    if (comma == std::string::npos) return true;
    start = comma + 1;
  }
}

bool IsCostModel2Key(const std::string& key) {
  static const std::set<std::string> kKeys = {
      "c_cr", "c_job_flush", "c_job_l0", "c_job_deep", "c_job_move",
      "c_st", "c_ib",        "c_mt",     "c_get0",     "c_sc0",
      "c_put", "p_dev",      "lambda",   "n_win"};
  return kKeys.count(key) > 0 || key.rfind("kappa_b_", 0) == 0 ||
         key.rfind("kappa_j_", 0) == 0;
}

// As cost_model_v2.load_prices: c_cr, c_ib, lambda and every kappa may be 0;
// the job prices, p_dev and the other step prices must be positive; n_win is
// a positive integer.
bool ParseCostModel2(Reader* r, CostModel2* v) {
  const auto non_negative = [r](const std::string& key, double* out) {
    return r->Number(key.c_str(), out) &&
           r->Check(*out >= 0, "need " + key + " >= 0");
  };
  const auto positive = [r](const std::string& key, double* out) {
    return r->Number(key.c_str(), out) &&
           r->Check(*out > 0, "need " + key + " > 0");
  };
  if (!non_negative("c_cr", &v->c_cr) || !positive("c_st", &v->c_st) ||
      !non_negative("c_ib", &v->c_ib) || !positive("c_mt", &v->c_mt) ||
      !positive("c_get0", &v->c_get0) || !positive("c_sc0", &v->c_sc0) ||
      !positive("c_put", &v->c_put) || !positive("p_dev", &v->p_dev) ||
      !non_negative("lambda", &v->lambda) ||
      !r->Integer("n_win", &v->n_win) || !r->Check(v->n_win > 0, "need n_win > 0")) {
    return false;
  }
  for (int k = 0; k < kNumJobKinds; ++k) {
    if (!positive(std::string("c_job_") + kJobKindNames[k], &v->job[k])) {
      return false;
    }
  }
  for (int x = 0; x < kNumStepTypes; ++x) {
    const std::string type = kStepTypeNames[x];
    if (!non_negative("kappa_b_" + type, &v->kappa_b[x])) return false;
    for (int k = 0; k < kNumJobKinds; ++k) {
      if (!non_negative("kappa_j_" + type + "_" + kJobKindNames[k],
                        &v->kappa_j[x][k])) {
        return false;
      }
    }
  }
  return true;
}

}  // namespace

bool ParseFlatJson(const std::string& text,
                   std::map<std::string, JsonValue>* out, std::string* error) {
  return Parser(text, error).Object(out);
}

// apply_m: ":"-separated multipliers, each finite and within the bounds,
// L0's exactly 1 (A-Impl-1: L0 is never scaled).
static bool ParseApplyVector(const std::string& text, const Bounds& b,
                             std::vector<double>* out, Reader* r) {
  out->clear();
  size_t start = 0;
  for (;;) {
    const size_t colon = text.find(':', start);
    const std::string item = text.substr(
        start, colon == std::string::npos ? std::string::npos : colon - start);
    char* end = nullptr;
    const double value = std::strtod(item.c_str(), &end);
    if (item.empty() || end != item.c_str() + item.size() ||
        !std::isfinite(value)) {
      return r->Fail("apply_m: \"" + item + "\" is not a number");
    }
    out->push_back(value);
    if (colon == std::string::npos) break;
    start = colon + 1;
  }
  if ((*out)[0] != 1) return r->Fail("apply_m: L0's value must be 1");
  for (size_t i = 1; i < out->size(); ++i) {
    if ((*out)[i] < b.m_min || (*out)[i] > b.m_max) {
      return r->Fail("apply_m: every value must lie in [m_min, m_max]");
    }
  }
  return true;
}

// apply_schedule: ";"-separated "op|m|k0" entries. Each op a positive
// integer above the one before; m as apply_m; k0 0 (keep) or within
// [k0_min, k0_cap].
static bool ParseSchedule(const std::string& text, const Bounds& b,
                          std::vector<ScheduledChange>* out, Reader* r) {
  out->clear();
  size_t start = 0;
  for (;;) {
    const size_t semi = text.find(';', start);
    const std::string entry = text.substr(
        start, semi == std::string::npos ? std::string::npos : semi - start);
    const std::string where =
        "apply_schedule entry " + std::to_string(out->size() + 1);
    const size_t bar1 = entry.find('|');
    const size_t bar2 =
        bar1 == std::string::npos ? std::string::npos : entry.find('|', bar1 + 1);
    if (bar2 == std::string::npos || entry.find('|', bar2 + 1) != std::string::npos) {
      return r->Fail(where + ": \"" + entry + "\" is not op|m|k0");
    }
    const std::string op = entry.substr(0, bar1);
    const std::string k0 = entry.substr(bar2 + 1);
    char* end = nullptr;
    const unsigned long long at = std::strtoull(op.c_str(), &end, 10);
    if (op.empty() || op[0] == '-' || end != op.c_str() + op.size() || at == 0 ||
        (!out->empty() && at <= out->back().at_op)) {
      return r->Fail(where + ": need op a positive integer above the one before");
    }
    const long k = std::strtol(k0.c_str(), &end, 10);
    if (k0.empty() || end != k0.c_str() + k0.size() ||
        (k != 0 && (k < b.k0_min || k > b.k0_cap))) {
      return r->Fail(where + ": need k0 0 or k0_min <= k0 <= k0_cap");
    }
    ScheduledChange change;
    change.at_op = at;
    change.k0 = static_cast<int>(k);
    if (!ParseApplyVector(entry.substr(bar1 + 1, bar2 - bar1 - 1), b, &change.m,
                          r)) {
      return false;
    }
    out->push_back(std::move(change));
    if (semi == std::string::npos) break;
    start = semi + 1;
  }
  return true;
}

// The turn mode's keys (config.h TurnConfig), each refused in other modes.
static const char* const kTurnKeys[] = {
    "turn_ops",          "turn_acting",           "turn_arch",
    "turn_kappa",        "turn_margin",           "turn_sigma_max",
    "turn_glide_share",  "turn_forecast_turns",   "turn_guard_owed_bytes",
    "turn_guard_l0_flushes", "turn_safety_l0_flushes",
    "turn_safety_pending_bytes", "turn_k_defer_max", "turn_renew_band",
    "turn_max_topups",   "turn_explore_start",    "turn_explore_end",
    "turn_explore_turns", "turn_k_rungs",         "turn_m_rungs",
    "turn_decay",        "turn_prior",            "turn_l0_bill",
    "turn_compact_floor"};

// The level clock's periods (turn_periods): ":"-separated whole numbers in
// [0, 1000000], one per acting level, the first (L0's) 1.
static bool ParsePeriods(const std::string& text, int acting,
                         std::vector<int>* out, Reader* r) {
  out->clear();
  size_t start = 0;
  for (;;) {
    const size_t colon = text.find(':', start);
    const std::string item = text.substr(
        start, colon == std::string::npos ? std::string::npos : colon - start);
    char* end = nullptr;
    const double value = std::strtod(item.c_str(), &end);
    if (item.empty() || end != item.c_str() + item.size() ||
        !std::isfinite(value) || value < 0 || value > 1000000 ||
        value != std::floor(value)) {
      return r->Fail("turn_periods: \"" + item +
                     "\" is not a whole number in [0, 1000000]");
    }
    out->push_back(static_cast<int>(value));
    if (colon == std::string::npos) break;
    start = colon + 1;
  }
  return r->Check(static_cast<int>(out->size()) == acting,
                  "turn_periods needs one period per acting level") &&
         r->Check(out->front() == 1, "turn_periods: L0's period is 1");
}

// A rung ladder: ":"-separated finite numbers, ascending, at most 16; K's
// whole files.
static bool ParseRungs(const char* key, const std::string& text, bool whole,
                       std::vector<double>* out, Reader* r) {
  out->clear();
  size_t start = 0;
  for (;;) {
    const size_t colon = text.find(':', start);
    const std::string item = text.substr(
        start, colon == std::string::npos ? std::string::npos : colon - start);
    char* end = nullptr;
    const double value = std::strtod(item.c_str(), &end);
    if (item.empty() || end != item.c_str() + item.size() ||
        !std::isfinite(value) || !(value > 0) ||
        (whole && value != std::floor(value))) {
      return r->Fail(std::string(key) + ": \"" + item + "\" is not a " +
                     (whole ? "positive whole number" : "positive number"));
    }
    if (!out->empty() && !(value > out->back())) {
      return r->Fail(std::string(key) + ": rungs must ascend");
    }
    out->push_back(value);
    if (out->size() > 16) return r->Fail(std::string(key) + ": at most 16 rungs");
    if (colon == std::string::npos) return true;
    start = colon + 1;
  }
}

static bool ParseTurn(Reader* r, const Bounds& b, TurnConfig* t) {
  const auto number = [r](const char* key, double* out, bool ok_if(double),
                          const char* need) {
    return r->Number(key, out) &&
           r->Check(ok_if(*out), std::string("need ") + need);
  };
  const auto integer = [r](const char* key, int* out, int lo, int hi) {
    return r->Integer(key, out) &&
           r->Check(*out >= lo && *out <= hi,
                    std::string("need ") + std::to_string(lo) + " <= " + key +
                        " <= " + std::to_string(hi));
  };
  std::string arch, k_rungs, m_rungs;
  int decay = 1, prior = 0, l0_bill = 0, compact_floor = 0;
  if (!number("turn_ops", &t->turn_ops,
              [](double v) { return v >= 1000 && v < 1e15 && v == std::floor(v); },
              "turn_ops an integer >= 1000") ||
      !integer("turn_acting", &t->acting, 1, 16) ||
      !r->String("turn_arch", &arch) ||
      !r->Check(arch == "factored" || arch == "vdn",
                "need turn_arch \"factored\" or \"vdn\"") ||
      !number("turn_kappa", &t->kappa, [](double v) { return v > 0; },
              "turn_kappa > 0") ||
      !integer("turn_decay", &decay, 0, 1) ||
      !integer("turn_prior", &prior, 0, 1) ||
      !integer("turn_l0_bill", &l0_bill, 0, 1) ||
      !integer("turn_compact_floor", &compact_floor, 0, 1) ||
      !number("turn_margin", &t->margin,
              [](double v) { return v > 0 && v < 1; }, "0 < turn_margin < 1") ||
      !r->Number("turn_sigma_max", &t->sigma_max) ||
      !r->Check(t->sigma_max > 1 + t->margin,
                "need turn_sigma_max > 1 + turn_margin") ||
      !number("turn_glide_share", &t->glide_share,
              [](double v) { return v > 0 && v <= 1; },
              "0 < turn_glide_share <= 1") ||
      !integer("turn_forecast_turns", &t->forecast_turns, 1, 1000) ||
      !number("turn_guard_owed_bytes", &t->guard_owed_bytes,
              [](double v) { return v > 0; }, "turn_guard_owed_bytes > 0") ||
      !integer("turn_guard_l0_flushes", &t->guard_l0_flushes, 0, 1000) ||
      !integer("turn_safety_l0_flushes", &t->safety_l0_flushes, 0, 1000) ||
      !number("turn_safety_pending_bytes", &t->safety_pending_bytes,
              [](double v) { return v > 0; }, "turn_safety_pending_bytes > 0") ||
      !integer("turn_k_defer_max", &t->k_defer_max, 2, 1000) ||
      !number("turn_renew_band", &t->renew_band,
              [](double v) { return v >= 0 && v <= 1; },
              "0 <= turn_renew_band <= 1") ||
      !integer("turn_max_topups", &t->max_topups, 0, 16) ||
      !number("turn_explore_start", &t->explore_start,
              [](double v) { return v >= 0 && v < 1; },
              "0 <= turn_explore_start < 1") ||
      !number("turn_explore_end", &t->explore_end,
              [](double v) { return v >= 0 && v < 1; },
              "0 <= turn_explore_end < 1") ||
      !number("turn_explore_turns", &t->explore_turns,
              [](double v) { return v >= 0; }, "turn_explore_turns >= 0") ||
      !r->String("turn_k_rungs", &k_rungs) ||
      !ParseRungs("turn_k_rungs", k_rungs, true, &t->k_rungs, r) ||
      !r->String("turn_m_rungs", &m_rungs) ||
      !ParseRungs("turn_m_rungs", m_rungs, false, &t->m_rungs, r)) {
    return false;
  }
  t->arch = arch == "vdn" ? 1 : 0;
  t->decay = decay == 1;
  t->prior = prior == 1;
  t->l0_bill = l0_bill == 1;
  t->compact_floor = compact_floor == 1;
  // The compact step (turn_compact_step): optional; absent means off.
  int compact_step = 0;
  if (r->Has("turn_compact_step") &&
      !integer("turn_compact_step", &compact_step, 0, 1)) {
    return false;
  }
  t->compact_step = compact_step == 1;
  // The guard on added work only (turn_guard_added): optional; absent means
  // off.
  int guard_added = 0;
  if (r->Has("turn_guard_added") &&
      !integer("turn_guard_added", &guard_added, 0, 1)) {
    return false;
  }
  t->guard_added = guard_added == 1;
  // L0's own exploration (turn_l0_explore_own): optional; absent means off.
  // With L0 alone there is no deep draw to keep it apart from.
  int l0_explore_own = 0;
  if (r->Has("turn_l0_explore_own") &&
      (!integer("turn_l0_explore_own", &l0_explore_own, 0, 1) ||
       !r->Check(l0_explore_own == 0 || t->acting >= 2,
                 "turn_l0_explore_own 1 needs turn_acting >= 2"))) {
    return false;
  }
  t->l0_explore_own = l0_explore_own == 1;
  // No random tries for an untrained deep level (turn_deep_explore_trained):
  // optional; absent means off. Only the VDN arm has one net per level.
  int deep_explore_trained = 0;
  if (r->Has("turn_deep_explore_trained") &&
      (!integer("turn_deep_explore_trained", &deep_explore_trained, 0, 1) ||
       !r->Check(deep_explore_trained == 0 || (t->acting >= 2 && t->arch == 1),
                 "turn_deep_explore_trained 1 needs turn_acting >= 2 and "
                 "turn_arch vdn"))) {
    return false;
  }
  t->deep_explore_trained = deep_explore_trained == 1;
  // Moves scored against hold (turn_hold_ref): optional; absent means off.
  // Only the VDN arm's per-level outputs are read that way.
  int hold_ref = 0;
  if (r->Has("turn_hold_ref") &&
      (!integer("turn_hold_ref", &hold_ref, 0, 1) ||
       !r->Check(hold_ref == 0 || t->arch == 1,
                 "turn_hold_ref 1 needs turn_arch vdn"))) {
    return false;
  }
  t->hold_ref = hold_ref == 1;
  t->periods.clear();
  t->slow_explore_decisions = 0;
  if (r->Has("turn_periods")) {
    std::string periods;
    if (!r->String("turn_periods", &periods) ||
        !ParsePeriods(periods, t->acting, &t->periods, r) ||
        !r->Check(!t->decay, "turn_periods needs turn_decay 0 (a held level "
                             "keeps its setting)") ||
        !integer("turn_slow_explore_decisions", &t->slow_explore_decisions, 1,
                 1000000)) {
      return false;
    }
  } else if (r->Has("turn_slow_explore_decisions")) {
    return r->Fail("\"turn_slow_explore_decisions\" needs turn_periods");
  }
  // Bootstrapped heads for the deep levels (turn_heads, turn_head_turns,
  // turn_head_agree): optional; absent means one head, as before.
  t->heads = 1;
  t->head_turns = 0;
  t->head_agree = 0;
  if (r->Has("turn_heads") && !integer("turn_heads", &t->heads, 1, 64)) {
    return false;
  }
  if (t->heads > 1) {
    if (!r->Check(t->arch == 1 && t->acting >= 2,
                  "turn_heads above 1 needs turn_arch vdn and turn_acting >= 2") ||
        !r->Check(!t->periods.empty(),
                  "turn_heads above 1 needs turn_periods (the level clock)") ||
        !r->Check(t->l0_explore_own,
                  "turn_heads above 1 needs turn_l0_explore_own 1 (L0 keeps "
                  "its own coin)") ||
        !r->Check(!t->deep_explore_trained,
                  "turn_heads above 1 replaces the deep levels' random tries: "
                  "turn_deep_explore_trained must be 0") ||
        !integer("turn_head_turns", &t->head_turns, 1, 1000000)) {
      return false;
    }
    if (r->Has("turn_head_agree") &&
        !number("turn_head_agree", &t->head_agree,
                [](double v) { return v >= 0 && v <= 1; },
                "0 <= turn_head_agree <= 1")) {
      return false;
    }
  } else if (r->Has("turn_head_turns") || r->Has("turn_head_agree")) {
    return r->Fail(
        "\"turn_head_turns\" and \"turn_head_agree\" need turn_heads above 1");
  }
  // Clean deep masks & deep compact_step (turn_deep_clean_masks): optional;
  // absent means off.
  int deep_clean_masks = 0;
  if (r->Has("turn_deep_clean_masks") &&
      !integer("turn_deep_clean_masks", &deep_clean_masks, 0, 1)) {
    return false;
  }
  t->deep_clean_masks = deep_clean_masks == 1;
  // Direct target-rung action space for deep levels (turn_target_rungs,
  // turn_deep_switch_margin): optional; absent means off.
  int target_rungs = 0;
  t->deep_switch_margin = 0;
  if (r->Has("turn_target_rungs") &&
      !integer("turn_target_rungs", &target_rungs, 0, 1)) {
    return false;
  }
  t->target_rungs = target_rungs == 1;
  if (t->target_rungs) {
    if (!r->Check(t->arch == 1 && t->acting >= 2,
                  "turn_target_rungs 1 needs turn_arch vdn and turn_acting >= 2") ||
        !r->Check(!t->periods.empty(),
                  "turn_target_rungs 1 needs turn_periods (the level clock)") ||
        !r->Check(!t->decay, "turn_target_rungs 1 needs turn_decay 0") ||
        !r->Check(t->heads == 1, "turn_target_rungs 1 needs turn_heads 1")) {
      return false;
    }
    if (r->Has("turn_deep_switch_margin") &&
        !number("turn_deep_switch_margin", &t->deep_switch_margin,
                [](double v) { return v >= 0 && std::isfinite(v); },
                "turn_deep_switch_margin >= 0")) {
      return false;
    }
  } else if (r->Has("turn_deep_switch_margin")) {
    return r->Fail("\"turn_deep_switch_margin\" needs turn_target_rungs 1");
  }
  // Direct target-rung action space for L0 (turn_l0_target_rungs,
  // turn_l0_switch_margin): optional; absent means off. Its weights hold no
  // network, so a deep level is either on target rungs too or absent.
  int l0_target_rungs = 0;
  t->l0_switch_margin = 0;
  if (r->Has("turn_l0_target_rungs") &&
      !integer("turn_l0_target_rungs", &l0_target_rungs, 0, 1)) {
    return false;
  }
  t->l0_target_rungs = l0_target_rungs == 1;
  if (t->l0_target_rungs) {
    if (!r->Check(t->arch == 1, "turn_l0_target_rungs 1 needs turn_arch vdn") ||
        !r->Check(!t->periods.empty(),
                  "turn_l0_target_rungs 1 needs turn_periods (the level clock)") ||
        !r->Check(!t->decay, "turn_l0_target_rungs 1 needs turn_decay 0") ||
        !r->Check(t->heads == 1, "turn_l0_target_rungs 1 needs turn_heads 1") ||
        !r->Check(!t->prior, "turn_l0_target_rungs 1 needs turn_prior 0") ||
        !r->Check(!t->l0_bill, "turn_l0_target_rungs 1 needs turn_l0_bill 0") ||
        !r->Check((t->acting == 1 && !t->target_rungs) ||
                      (t->acting >= 2 && t->target_rungs),
                  "turn_l0_target_rungs 1 needs turn_acting 1 with "
                  "turn_target_rungs 0, or turn_acting >= 2 with "
                  "turn_target_rungs 1")) {
      return false;
    }
    if (r->Has("turn_l0_switch_margin") &&
        !number("turn_l0_switch_margin", &t->l0_switch_margin,
                [](double v) { return v >= 0 && std::isfinite(v); },
                "turn_l0_switch_margin >= 0")) {
      return false;
    }
  } else if (r->Has("turn_l0_switch_margin")) {
    return r->Fail("\"turn_l0_switch_margin\" needs turn_l0_target_rungs 1");
  }
  // The m ladder holds native (1); the K ladder's native is the host's
  // trigger, checked against it (CheckConfigAgainstHost).
  Ladder ladder;
  std::string why;
  if (!MakeLadder(t->m_rungs, 1.0, &ladder, &why)) {
    return r->Fail("turn_m_rungs: " + why);
  }
  return r->Check(t->m_rungs.front() >= b.m_min && t->m_rungs.back() <= b.m_max,
                  "turn_m_rungs must lie within [m_min, m_max]");
}

bool ParseConfig(const std::string& text, Config* c, std::string* error) {
  std::map<std::string, JsonValue> values;
  if (!ParseFlatJson(text, &values, error)) return false;
  Reader r(values, error);
  if (!r.String("decision_log", &c->decision_log) ||
      !r.String("transition_log", &c->transition_log)) {
    return false;
  }
  for (const auto& entry : values) {
    if (KnownKeys().count(entry.first) == 0) {
      return r.Fail("unknown key \"" + entry.first + "\"");
    }
  }

  Bounds& b = c->bounds;
  if (!r.Number("m_min", &b.m_min) || !r.Number("m_max", &b.m_max) ||
      !r.Integer("k0_min", &b.k0_min) || !r.Integer("k0_cap", &b.k0_cap) ||
      !r.Number("epsilon", &b.epsilon) || !r.Number("phi_min", &b.phi_min) ||
      !r.Number("alpha", &b.alpha) || !r.Number("kappa_d", &b.kappa_d) ||
      !r.Number("kappa_a", &b.kappa_a) || !r.Number("k", &c->k) ||
      !r.Number("b_max", &c->b_max) || !r.Number("beta_w", &c->beta_w) ||
      !r.Number("beta_r", &c->beta_r) || !r.Number("beta_s", &c->beta_s) ||
      !r.Number("c_w", &c->c_w) || !r.Number("c_f", &c->c_f) ||
      !r.Number("c_blk", &c->c_blk) || !r.Number("c_sk", &c->c_sk) ||
      !r.Number("c_open", &c->c_open) || !r.Number("c_s", &c->c_s) ||
      !r.Number("q_bar", &c->q_bar) ||
      !r.Number("setoptions_min_interval_ms", &c->setoptions_min_interval_ms) ||
      !r.String("mode", &c->mode_name)) {
    return false;
  }
  // m = 1 is the fallback and the start, so it must be admissible, and the
  // fork refuses any multiplier outside its own bounds: a config wider than
  // them would make every Apply fail mid-run.
  if (!r.Check(b.m_min <= 1 && b.m_max >= 1, "need m_min <= 1 <= m_max") ||
      !r.Check(b.m_min >= kForkMultiplierMin && b.m_max <= kForkMultiplierMax,
               "m_min and m_max must lie within the fork's [0.5, 2.0] "
               "(ColumnFamilyData::ValidateOptions)") ||
      // A-Impl-5: SetOptions calls are capped.
      !r.Check(c->setoptions_min_interval_ms > 0,
               "need setoptions_min_interval_ms > 0") ||
      !r.Check(b.epsilon > 0 && b.epsilon < 1, "need 0 < epsilon < 1") ||
      // Compact then lands at or above m_min (Pathway A §2, plan §3).
      !r.Check(b.phi_min >= b.m_min * (1 + b.epsilon),
               "need phi_min >= m_min * (1 + epsilon)") ||
      !r.Check(b.alpha > 1, "need alpha > 1") ||
      !r.Check(b.kappa_d > 0 && b.kappa_a > 0, "need kappa_d, kappa_a > 0") ||
      // A-Impl-6: the trigger range is [2, K_cap].
      !r.Check(b.k0_min >= 2 && b.k0_min <= b.k0_cap,
               "need 2 <= k0_min <= k0_cap") ||
      !r.Check(c->k > 0, "need k > 0") ||
      !r.Check(c->b_max > 0, "need b_max > 0") ||
      !r.Check(c->beta_w > 0 && c->beta_r > 0 && c->beta_s > 0,
               "need beta_w, beta_r, beta_s > 0") ||
      // D §1: c_s > 0 always.
      !r.Check(c->c_w > 0 && c->c_s > 0, "need c_w > 0 and c_s > 0") ||
      !r.Check(c->c_f >= 0 && c->c_blk >= 0 && c->c_sk >= 0,
               "need c_f, c_blk, c_sk >= 0") ||
      // D-21: the controller prices the reads' reopens, at stage 18's
      // measured c_open; a config without it is refused, not defaulted.
      !r.Check(c->c_open > 0, "need c_open > 0") ||
      !r.Check(c->q_bar > 0, "need q_bar > 0")) {
    return false;
  }

  if (c->mode_name == "hold-only") {
    c->mode = Mode::kHoldOnly;
  } else if (c->mode_name == "rules") {
    c->mode = Mode::kRules;
  } else if (c->mode_name == "prior-only") {
    c->mode = Mode::kPriorOnly;
  } else if (c->mode_name == "learned") {
    c->mode = Mode::kLearned;
  } else if (c->mode_name == "learned2") {
    c->mode = Mode::kLearned2;
  } else if (c->mode_name == "turn") {
    c->mode = Mode::kTurn;
  } else if (c->mode_name == "remote-inference") {
    return r.Fail("mode \"remote-inference\" is not built (Gate N6)");
  } else {
    return r.Fail("unknown mode \"" + c->mode_name + "\"");
  }

  if (!r.Integer("cost_model", &c->cost_model) ||
      !r.Check(c->cost_model == 1 || c->cost_model == 2,
               "need cost_model 1 or 2")) {
    return false;
  }
  if (c->cost_model == 2 && !ParseCostModel2(&r, &c->v2)) return false;
  if (c->cost_model == 1) {
    for (const auto& entry : values) {
      if (IsCostModel2Key(entry.first)) {
        return r.Fail("\"" + entry.first + "\" needs cost_model 2");
      }
    }
  }
  const bool learner = c->mode == Mode::kPriorOnly ||
                       c->mode == Mode::kLearned || c->mode == Mode::kLearned2;
  if (learner) {
    // H §3 and §7 price the D-23 terms; the learner modes run under cost
    // model 2 only (D-24 §2).
    if (!r.Check(c->cost_model == 2,
                 "mode \"" + c->mode_name + "\" needs cost_model 2") ||
        !r.Number("explore", &c->explore) ||
        !r.Check(c->explore >= 0 && c->explore < 1,
                 "need 0 <= explore < 1") ||
        !r.Integer("seed", &c->seed) || !r.Check(c->seed >= 0, "need seed >= 0")) {
      return false;
    }
  } else if (c->mode == Mode::kTurn) {
    // The turn mode explores at its own rate (turn_explore_*).
    if (!r.Check(c->cost_model == 2, "mode \"turn\" needs cost_model 2") ||
        !r.Check(!r.Has("explore"),
                 "\"explore\" is not used in mode \"turn\" (turn_explore_*"
                 " set its rate)") ||
        !r.Integer("seed", &c->seed) || !r.Check(c->seed >= 0, "need seed >= 0") ||
        // Compact-now and defer use the fork's whole range, and Flush checks
        // every vector against these bounds.
        !r.Check(b.m_min == kForkMultiplierMin && b.m_max == kForkMultiplierMax,
                 "mode \"turn\" needs m_min 0.5 and m_max 2") ||
        !ParseTurn(&r, b, &c->turn)) {
      return false;
    }
  } else if (r.Has("explore") || r.Has("seed")) {
    return r.Fail("\"explore\" and \"seed\" are for prior-only and learned"
                  " (or learned2, turn)");
  }
  if (c->mode != Mode::kTurn) {
    for (const char* key : kTurnKeys) {
      if (r.Has(key)) return r.Fail(std::string("\"") + key + "\" is for turn");
    }
    for (const char* key : {"turn_periods", "turn_slow_explore_decisions",
                            "turn_compact_step", "turn_guard_added",
                            "turn_l0_explore_own",
                            "turn_deep_explore_trained", "turn_hold_ref",
                            "turn_heads", "turn_head_turns",
                            "turn_head_agree", "turn_deep_clean_masks",
                            "turn_target_rungs", "turn_deep_switch_margin",
                            "turn_l0_target_rungs", "turn_l0_switch_margin"}) {
      if (r.Has(key)) return r.Fail(std::string("\"") + key + "\" is for turn");
    }
  }
  if (r.Has("apply_schedule")) {
    std::string schedule;
    if (c->mode != Mode::kHoldOnly) {
      return r.Fail("the apply keys are for hold-only");
    }
    if (r.Has("apply_at_op") || r.Has("apply_m") || r.Has("apply_k0")) {
      return r.Fail("apply_schedule replaces apply_at_op, apply_m and apply_k0");
    }
    if (!r.String("apply_schedule", &schedule) ||
        !ParseSchedule(schedule, c->bounds, &c->schedule, &r)) {
      return false;
    }
  } else if (r.Has("apply_at_op") || r.Has("apply_m") || r.Has("apply_k0")) {
    if (c->mode != Mode::kHoldOnly) {
      return r.Fail("the apply keys are for hold-only");
    }
    double at = 0;
    std::string m;
    if (!r.Number("apply_at_op", &at) ||
        !r.Check(at >= 1 && at == std::floor(at) && at < 1e18,
                 "need apply_at_op a positive integer") ||
        !r.String("apply_m", &m) ||
        !ParseApplyVector(m, c->bounds, &c->apply_m, &r)) {
      return false;
    }
    c->apply_at_op = static_cast<uint64_t>(at);
    if (r.Has("apply_k0") &&
        (!r.Integer("apply_k0", &c->apply_k0) ||
         !r.Check(c->apply_k0 >= c->bounds.k0_min &&
                      c->apply_k0 <= c->bounds.k0_cap,
                  "need k0_min <= apply_k0 <= k0_cap"))) {
      return false;
    }
    c->schedule = {{c->apply_at_op, c->apply_m, c->apply_k0}};
  }
  // The per-level read log (config.h level_reads): optional in every mode,
  // absent meaning 0 (a config written before the flag stays valid, the
  // fork's own test configs among them); 1 only where its lines are built.
  int level_reads = 0;
  if (r.Has("level_reads") &&
      (!r.Integer("level_reads", &level_reads) ||
       !r.Check(level_reads == 0 || level_reads == 1,
                "need level_reads 0 or 1") ||
       !r.Check(level_reads == 0 || c->mode == Mode::kHoldOnly ||
                    c->mode == Mode::kTurn,
                "level_reads 1 is for hold-only and turn"))) {
    return false;
  }
  c->level_reads = level_reads == 1;
  if (c->level_reads && c->mode == Mode::kHoldOnly) {
    double ops = 0;
    if (!r.Number("level_reads_ops", &ops) ||
        !r.Check(ops >= 1000 && ops < 1e15 && ops == std::floor(ops),
                 "need level_reads_ops an integer >= 1000")) {
      return false;
    }
    c->level_reads_ops = static_cast<uint64_t>(ops);
  } else if (r.Has("level_reads_ops")) {
    return r.Fail("\"level_reads_ops\" needs level_reads 1 in mode hold-only"
                  " (turn mode's window is its turn)");
  }
  if (c->mode == Mode::kLearned || c->mode == Mode::kLearned2 ||
      c->mode == Mode::kTurn) {
    int required = 0;
    if (!r.String("weights_path", &c->weights_path) ||
        !r.Check(!c->weights_path.empty(), "need a weights_path") ||
        !r.Number("push_interval_ms", &c->push_interval_ms) ||
        !r.Check(c->push_interval_ms > 0, "need push_interval_ms > 0") ||
        !r.Integer("weights_required", &required) ||
        !r.Check(required == 0 || required == 1,
                 "need weights_required 0 or 1")) {
      return false;
    }
    c->weights_required = required == 1;
  } else if (r.Has("weights_path") || r.Has("push_interval_ms") ||
             r.Has("weights_required")) {
    return r.Fail("the weights keys are for learned, learned2 and turn");
  }
  if (c->mode == Mode::kLearned2) {
    if (!r.Number("window_ops", &c->window_ops) ||
        !r.Check(c->window_ops >= 1000 && c->window_ops == std::floor(c->window_ops),
                 "need window_ops an integer >= 1000") ||
        !r.Integer("ensemble", &c->ensemble) ||
        !r.Check(c->ensemble >= 1 && c->ensemble <= 64,
                 "need 1 <= ensemble <= 64") ||
        !r.Number("vote_share", &c->vote_share) ||
        !r.Check(c->vote_share > 0.5 && c->vote_share <= 1,
                 "need 0.5 < vote_share <= 1") ||
        !r.Number("settle_turnovers", &c->settle_turnovers) ||
        !r.Check(c->settle_turnovers >= 0, "need settle_turnovers >= 0") ||
        !r.Number("measure_turnovers", &c->measure_turnovers) ||
        !r.Check(c->measure_turnovers >= 0, "need measure_turnovers >= 0") ||
        !r.Number("min_decision_ops", &c->min_decision_ops) ||
        !r.Check(c->min_decision_ops >= c->window_ops,
                 "need min_decision_ops >= window_ops")) {
      return false;
    }
    // The noise fix's keys, each optional (config.h); absent means off.
    c->window_cycles = 0;
    c->window_min_ops = 0;
    c->min_effect = 0;
    c->deep_frozen = false;
    c->k_trials = false;
    c->trial_block_ops = 0;
    c->trial_min_blocks = 0;
    c->trial_max_blocks = 0;
    c->trial_rest_ops = 0;
    c->trial_recent = 0;
    c->f2_inputs = 1;
    const auto optional_flag = [&r](const char* key, bool* out) {
      int v = 0;
      if (!r.Has(key)) return true;
      if (!r.Integer(key, &v) ||
          !r.Check(v == 0 || v == 1, std::string("need ") + key + " 0 or 1")) {
        return false;
      }
      *out = v == 1;
      return true;
    };
    if ((r.Has("window_cycles") &&
         (!r.Integer("window_cycles", &c->window_cycles) ||
          !r.Check(c->window_cycles >= 0, "need window_cycles >= 0"))) ||
        (r.Has("window_min_ops") &&
         (!r.Number("window_min_ops", &c->window_min_ops) ||
          !r.Check(c->window_min_ops >= 0 && c->window_min_ops <= c->window_ops,
                   "need 0 <= window_min_ops <= window_ops"))) ||
        (r.Has("min_effect") &&
         (!r.Number("min_effect", &c->min_effect) ||
          !r.Check(c->min_effect >= 0, "need min_effect >= 0"))) ||
        !optional_flag("deep_frozen", &c->deep_frozen) ||
        !optional_flag("k_trials", &c->k_trials) ||
        (r.Has("f2_inputs") &&
         (!r.Integer("f2_inputs", &c->f2_inputs) ||
          !r.Check(c->f2_inputs == 1 || c->f2_inputs == 2,
                   "need f2_inputs 1 or 2")))) {
      return false;
    }
    if (c->k_trials) {
      c->trial_recent = 20;
      if (!r.Check(c->window_cycles > 0,
                   "k_trials needs window_cycles > 0 (trials switch at "
                   "window boundaries)") ||
          !r.Number("trial_block_ops", &c->trial_block_ops) ||
          !r.Check(c->trial_block_ops >= 0, "need trial_block_ops >= 0") ||
          !r.Integer("trial_min_blocks", &c->trial_min_blocks) ||
          !r.Check(c->trial_min_blocks >= 2, "need trial_min_blocks >= 2") ||
          !r.Integer("trial_max_blocks", &c->trial_max_blocks) ||
          !r.Check(c->trial_max_blocks >= c->trial_min_blocks,
                   "need trial_max_blocks >= trial_min_blocks") ||
          !r.Number("trial_rest_ops", &c->trial_rest_ops) ||
          !r.Check(c->trial_rest_ops >= 0, "need trial_rest_ops >= 0") ||
          (r.Has("trial_recent") &&
           (!r.Integer("trial_recent", &c->trial_recent) ||
            !r.Check(c->trial_recent >= 1 && c->trial_recent <= 1000,
                     "need 1 <= trial_recent <= 1000")))) {
        return false;
      }
    } else {
      for (const char* key : {"trial_block_ops", "trial_min_blocks",
                              "trial_max_blocks", "trial_rest_ops",
                              "trial_recent"}) {
        if (r.Has(key)) {
          return r.Fail(std::string("\"") + key + "\" needs k_trials 1");
        }
      }
    }
  } else {
    for (const char* key : {"window_ops", "ensemble", "vote_share",
                            "settle_turnovers", "measure_turnovers",
                            "min_decision_ops", "window_cycles",
                            "window_min_ops", "min_effect", "deep_frozen",
                            "k_trials", "trial_block_ops", "trial_min_blocks",
                            "trial_max_blocks", "trial_rest_ops",
                            "trial_recent", "f2_inputs"}) {
      if (r.Has(key)) {
        return r.Fail(std::string("\"") + key + "\" is for learned2");
      }
    }
  }

  if (r.Has("rules")) {
    std::string names;
    if (!r.String("rules", &names) || !ParseRules(names, &c->rules, &r)) {
      return false;
    }
  }
  if (c->mode == Mode::kRules &&
      !r.Check(!c->rules.empty(), "rules mode needs \"rules\"")) {
    return false;
  }
  if (c->HasRule("l0_early") &&
      (!r.Number("rule_l0_early_read_ratio", &c->rule_l0_early_read_ratio) ||
       !r.Check(c->rule_l0_early_read_ratio > 0,
                "need rule_l0_early_read_ratio > 0"))) {
    return false;
  }
  if (c->HasRule("neighbour_release") &&
      (!r.Number("rule_release_fill", &c->rule_release_fill) ||
       !r.Check(c->rule_release_fill > 0 && c->rule_release_fill <= 1,
                "need 0 < rule_release_fill <= 1"))) {
    return false;
  }
  if (c->HasRule("garbage_hold") &&
      (!r.Number("rule_garbage_drop", &c->rule_garbage_drop) ||
       !r.Check(c->rule_garbage_drop > 0 && c->rule_garbage_drop < 1,
                "need 0 < rule_garbage_drop < 1"))) {
    return false;
  }
  return true;
}

bool LoadConfig(const std::string& path, Config* config, std::string* error) {
  std::ifstream file(path, std::ios::binary);
  if (!file) {
    *error = "config: cannot read " + path;
    return false;
  }
  std::stringstream text;
  text << file.rdbuf();
  return ParseConfig(text.str(), config, error);
}

bool CheckConfigAgainstHost(const Config& config, int l0_trigger,
                            int l0_slowdown_trigger, std::string* error) {
  const Bounds& b = config.bounds;
  if (l0_trigger < b.k0_min || l0_trigger > b.k0_cap) {
    *error = "config: the configured L0 trigger " + std::to_string(l0_trigger) +
             " is outside [k0_min, k0_cap]";
    return false;
  }
  if (b.k0_cap > l0_slowdown_trigger - 1) {
    *error = "config: k0_cap must be below the slowdown trigger " +
             std::to_string(l0_slowdown_trigger) + " (A-Impl-6)";
    return false;
  }
  if (config.mode == Mode::kTurn) {
    const TurnConfig& t = config.turn;
    Ladder ladder;
    std::string why;
    if (!MakeLadder(t.k_rungs, l0_trigger, &ladder, &why)) {
      *error = "config: turn_k_rungs must hold the configured L0 trigger " +
               std::to_string(l0_trigger) + " (" + why + ")";
      return false;
    }
    // No trigger the turn mode sends (a rung, or defer's) reaches the
    // slowdown trigger.
    if (t.k_rungs.back() > l0_slowdown_trigger - 1 ||
        t.k_defer_max > l0_slowdown_trigger - 1) {
      *error = "config: turn_k_rungs and turn_k_defer_max must stay below the "
               "slowdown trigger " + std::to_string(l0_slowdown_trigger);
      return false;
    }
  }
  return true;
}

}  // namespace rlc
