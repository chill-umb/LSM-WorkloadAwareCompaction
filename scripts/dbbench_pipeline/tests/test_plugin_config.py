"""plugin_config.py: each value comes from the file that fixes it, every
missing value is named, and the smoke config the preflight composes agrees
with the one controller/tests/config_test.cc proves the plugin accepts.
Arms: hold and turn_vdn (the rules, prior, learned, learned2 and factored
turn arms were retired on 2026-12-01)."""
import importlib.util
import json
import os
import unittest
from pathlib import Path

import research_objective

PIPELINE = Path(__file__).resolve().parents[1]
ROOT = PIPELINE.parents[1]
spec = importlib.util.spec_from_file_location(
    "plugin_config", PIPELINE / "lib" / "plugin_config.py")
pc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pc)
CONTRACT, _ = research_objective.load_contract()
ADMISSION = json.loads((ROOT / "config" / "admission_test.json").read_text())
# Shared with controller/tests/config_test.cc, which parses it.
SMOKE_FIXTURE = ROOT / "controller" / "tests" / "fixtures" / "smoke_config.json"
# The turn arm's config from the shipped settings, which turn_plugin_test.cc
# parses (regenerate with RL_REGEN_GOLDEN=1 after an intended change).
TURN_FIXTURE = ROOT / "controller" / "tests" / "fixtures" / "turn_config.json"

BOUNDS = {"m_min": 0.5, "m_max": 2.0, "k0_min": 2, "k0_cap": 8,
          "epsilon": 0.15, "phi_min": 0.575, "alpha": 1.5, "kappa_d": 0.25,
          "kappa_a": 1.0, "setoptions_min_interval_ms": 100,
          "units": {"m_min": "documentation keys are ignored"}}
SETTINGS = {"b_max": 2.0}
# Final prices (PREREGISTRATION D-22 f): two sessions agreed.
PRICES = {"schema": 5, "kind": "final",
          "reproducibility": {"passed": True, "tolerance":
                              CONTRACT["prices"]["reproducibility_tolerance"]},
          "price_per_core_second": CONTRACT["prices"]["price_per_core_second"],
          "c_w": 2e-15, "c_f": 3e-13, "c_blk": 4e-12, "c_sk": 5e-12,
          "c_open": 6e-11, "reopen_timer": {"seconds_per_reopen": 8.3e-6}}
# controller/config.cc's keys: every one required.
# c_open is one since D-21: the controller prices each level's reopens;
# level_reads since 2026-11-10 (the per-level read log, 0 unless set).
ALWAYS = {"mode", "decision_log", "transition_log", "m_min", "m_max",
          "k0_min", "k0_cap", "epsilon", "phi_min", "alpha", "kappa_d",
          "kappa_a", "setoptions_min_interval_ms", "k", "b_max", "beta_w",
          "beta_r", "beta_s", "c_w", "c_f", "c_blk", "c_sk", "c_open", "c_s",
          "q_bar", "cost_model", "level_reads"}
# A schema-6 (cost model 2) record for the turn_vdn arm (D-23, D-24 §2).
KINDS = ("flush", "l0", "deep", "move")
TYPES = ("probe", "block", "seek", "reopen", "step", "iblock", "memtable",
         "get0", "scan0", "put")
PRICES6 = {**PRICES, "schema": 6, "kind": "provisional", "cost_model": 2,
           "c_cr": 0.0, "c_st": 3.4e-16, "c_ib": 0.0, "c_mt": 1e-15,
           "c_get0": 2e-15, "c_sc0": 3e-15, "c_put": 4e-15,
           "job_prices": {"flush": 2.5e-12, "l0": 1.5e-12, "deep": 3.1e-12,
                          "move": 2.9e-12},
           "kappa": {"lambda": 0.0, "B": {x: 1e-9 for x in TYPES},
                     "J": {x: {k: 0.0 for k in KINDS} for x in TYPES}},
           "n_win": 1000}
SHIPPED_TURN = json.loads((ROOT / "config" / "turn_settings.json").read_text())


def compose(arm="hold", contract=CONTRACT, **changes):
    sources = {"bounds": BOUNDS, "settings": SETTINGS, "prices": PRICES,
               "admission": ADMISSION, "contract": contract,
               "decision_log": "d.jsonl", "transition_log": "t.jsonl",
               **changes}
    return pc.compose(arm, "read", "assoc", **sources)


def with_qbar(value):
    contract = json.loads(json.dumps(CONTRACT))
    contract["reference_rate"]["ops_per_second"]["assoc"] = value
    return contract


class ComposeTest(unittest.TestCase):
    def test_every_value_from_its_source(self):
        config, filled = compose(contract=with_qbar(61234.5))
        self.assertEqual(filled, [])
        self.assertEqual(set(config), ALWAYS)
        self.assertEqual(config["mode"], "hold-only")
        self.assertEqual(config["epsilon"], 0.15)
        self.assertEqual(config["b_max"], 2.0)
        # Read priority at the headline beta* = 10 (D-13).
        self.assertEqual((config["beta_w"], config["beta_r"], config["beta_s"]),
                         (1.0, 10.0, 1.0))
        self.assertEqual(config["q_bar"], 61234.5)
        self.assertEqual(config["c_blk"], 4e-12)
        # D-21: stage 18's measured c_open, passed through unchanged.
        self.assertEqual(config["c_open"], 6e-11)
        self.assertEqual(config["c_s"],
                         CONTRACT["prices"]["storage_price_per_byte_second"])
        self.assertEqual(config["k"], ADMISSION["k"])

    def test_beta_star_other_than_the_headline_is_diagnostic_only(self):
        def weights(mode, **changes):
            sources = {"bounds": BOUNDS, "settings": SETTINGS,
                       "prices": PRICES, "admission": ADMISSION,
                       "contract": with_qbar(1.0), "decision_log": "d.jsonl",
                       "transition_log": "t.jsonl", **changes}
            config, _ = pc.compose("hold", mode, "assoc", **sources)
            return config["beta_w"], config["beta_r"], config["beta_s"]
        # A reported beta* (2, 5, 10) in a diagnostic run: only beta changes.
        self.assertEqual(weights("write", beta_star=5, diagnostic=True),
                         (5.0, 1.0, 1.0))
        self.assertEqual(weights("read", beta_star=5, diagnostic=True),
                         (1.0, 5.0, 1.0))
        self.assertEqual(weights("space", beta_star=2, diagnostic=True),
                         (1.0, 1.0, 2.0))
        # beta* does not enter balanced mode.
        self.assertEqual(weights("balanced", beta_star=5, diagnostic=True),
                         (1.0, 1.0, 1.0))
        # The headline, named or not, needs no diagnostic run.
        self.assertEqual(weights("read", beta_star=10), (1.0, 10.0, 1.0))
        self.assertEqual(weights("read"), (1.0, 10.0, 1.0))
        with self.assertRaisesRegex(ValueError, "diagnostic run only"):
            weights("write", beta_star=5)
        with self.assertRaisesRegex(ValueError, "not one the contract reports"):
            weights("write", beta_star=3, diagnostic=True)

    def test_turn_vdn_gets_cost_model_2_and_a_diagnostic_q_bar_stand_in(self):
        learner = pc.learner_values(SHIPPED_TURN)
        config, filled = compose("turn_vdn", contract=with_qbar(61234.5),
                                 prices=PRICES6, diagnostic=True, learner=learner,
                                 weights_path="/w.bin", seed=4, decay=1)
        self.assertEqual(filled, [])
        self.assertEqual(config["mode"], "turn")
        self.assertEqual(config["cost_model"], 2)
        self.assertEqual(config["c_job_deep"], 3.1e-12)
        self.assertEqual(config["p_dev"], PRICES6["price_per_core_second"])
        self.assertEqual(config["kappa_b_put"], 1e-9)
        self.assertEqual(config["kappa_j_probe_move"], 0.0)
        self.assertEqual(config["n_win"], 1000)
        self.assertEqual((config["seed"], config["weights_path"]), (4, "/w.bin"))
        # The stand-in: diagnostic only, never over a contract value.
        standin, _ = compose("turn_vdn", prices=PRICES6, diagnostic=True,
                             learner=learner, weights_path="/w.bin", seed=4,
                             decay=1, q_bar_standin=50000.0)
        self.assertEqual(standin["q_bar"], 50000.0)
        with self.assertRaisesRegex(ValueError, "diagnostic run only"):
            compose("turn_vdn", prices=PRICES6, learner=learner,
                    weights_path="/w.bin", seed=4, decay=1, q_bar_standin=50000.0)
        with self.assertRaisesRegex(ValueError, "the contract has a q-bar"):
            compose("turn_vdn", contract=with_qbar(61234.5), prices=PRICES6,
                    diagnostic=True, learner=learner, weights_path="/w.bin",
                    seed=4, decay=1, q_bar_standin=50000.0)
        # The hold arm stays on cost model 1.
        hold, _ = compose("hold", contract=with_qbar(61234.5))
        self.assertEqual(hold["cost_model"], 1)
        self.assertNotIn("c_st", hold)

    def test_the_turn_arm_gets_its_keys_from_the_turn_settings(self):
        learner = pc.learner_values(SHIPPED_TURN)
        config, filled = compose("turn_vdn", prices=PRICES6, diagnostic=True,
                                 learner=learner, weights_path="/w.bin", seed=4,
                                 q_bar_standin=50000.0,
                                 decision_log="decisions.jsonl",
                                 transition_log="transitions.jsonl", decay=1)
        self.assertEqual(filled, [])
        self.assertEqual((config["mode"], config["turn_arch"]), ("turn", "vdn"))
        self.assertEqual(config["turn_decay"], 1)
        self.assertEqual(config["cost_model"], 2)
        self.assertEqual(config["weights_path"], "/w.bin")
        self.assertEqual(config["seed"], 4)
        self.assertNotIn("explore", config)       # the turn's own rate
        for key in (*pc.TURN_KEYS, "push_interval_ms", "weights_required"):
            self.assertEqual(config[key], SHIPPED_TURN["plugin"][key], key)
        # turn_plugin_test.cc parses the factored arm's config from the
        # shipped settings: the same config but its value function.
        factored = {**config, "turn_arch": "factored"}
        if os.environ.get("RL_REGEN_GOLDEN") == "1":
            TURN_FIXTURE.write_text(json.dumps(factored, indent=2,
                                               sort_keys=True) + "\n")
        self.assertEqual(factored, json.loads(TURN_FIXTURE.read_text()))
        # Without a turn key, the arm is refused and names it.
        partial = {k: v for k, v in learner.items() if k != "turn_kappa"}
        with self.assertRaisesRegex(ValueError, "turn_kappa"):
            compose("turn_vdn", prices=PRICES6, diagnostic=True, learner=partial,
                    weights_path="/w.bin", seed=4, q_bar_standin=50000.0, decay=1)
        with self.assertRaisesRegex(ValueError, "turn_m_rungs must be a string"):
            compose("turn_vdn", prices=PRICES6, diagnostic=True,
                    learner={**learner, "turn_m_rungs": 1.0},
                    weights_path="/w.bin", seed=4, q_bar_standin=50000.0, decay=1)

    def test_the_decay_flag(self):
        """DECAY: the turn arms' turn_decay, required
        there and nowhere else; 0, no decay, only in a diagnostic run."""
        shipped = json.loads((ROOT / "config" / "turn_settings.json").read_text())
        turn = dict(prices=PRICES6, learner=pc.learner_values(shipped),
                    weights_path="/w.bin", seed=4, q_bar_standin=50000.0)
        for arm in pc.TURN_ARMS:
            on, _ = compose(arm, diagnostic=True, decay=1, **turn)
            off, _ = compose(arm, diagnostic=True, decay=0, **turn)
            self.assertEqual((on["turn_decay"], off["turn_decay"]), (1, 0))
            # The flag is the only difference, so the config's identity (03's
            # plugin_config_sha256, in the fingerprint) tells the runs apart.
            self.assertEqual({k for k in on if on[k] != off[k]}, {"turn_decay"})
            with self.assertRaisesRegex(ValueError, "turn_decay"):
                compose(arm, diagnostic=True, **turn)
            with self.assertRaisesRegex(ValueError, "diagnostic run only"):
                compose(arm, decay=0, **turn)
            for bad in (2, -1, True, 0.5):
                with self.assertRaisesRegex(ValueError, "0 or 1"):
                    compose(arm, diagnostic=True, decay=bad, **turn)
        with self.assertRaisesRegex(ValueError, "turn arms"):
            compose("hold", contract=with_qbar(61234.5), decay=1)
        self.assertNotIn("turn_decay", compose("hold", contract=with_qbar(61234.5))[0])

    def test_the_prior_flag(self):
        """PRIOR: the turn arms' turn_prior, 0 by default; 1, the L0 prior,
        only in a diagnostic run and only for a turn arm."""
        shipped = json.loads((ROOT / "config" / "turn_settings.json").read_text())
        turn = dict(prices=PRICES6, learner=pc.learner_values(shipped),
                    weights_path="/w.bin", seed=4, q_bar_standin=50000.0, decay=1)
        for arm in pc.TURN_ARMS:
            off, _ = compose(arm, diagnostic=True, **turn)
            on, _ = compose(arm, diagnostic=True, prior=1, **turn)
            self.assertEqual((off["turn_prior"], on["turn_prior"]), (0, 1))
            # The flag is the only difference (03's plugin_config_sha256).
            self.assertEqual({k for k in on if on[k] != off[k]}, {"turn_prior"})
            with self.assertRaisesRegex(ValueError, "diagnostic run only"):
                compose(arm, prior=1, **turn)
            for bad in (2, -1, True, 0.5):
                with self.assertRaisesRegex(ValueError, "0 or 1"):
                    compose(arm, diagnostic=True, prior=bad, **turn)
        with self.assertRaisesRegex(ValueError, "turn arms"):
            compose("hold", contract=with_qbar(61234.5), diagnostic=True, prior=1)
        self.assertNotIn("turn_prior", compose("hold", contract=with_qbar(61234.5))[0])

    def test_the_l0_bill_and_compact_floor_flags(self):
        """L0_BILL and COMPACT_FLOOR: the turn arms' turn_l0_bill and
        turn_compact_floor, 0 by default; 1 only in a diagnostic run and only
        for a turn arm; the L0 bill only with turn_acting 1 and a trainer
        whose merge_charge is not "rate"."""
        shipped = json.loads((ROOT / "config" / "turn_settings.json").read_text())
        learner = pc.learner_values(shipped)
        alone = {**learner, "turn_acting": 1}
        turn = dict(prices=PRICES6, weights_path="/w.bin", seed=4,
                    q_bar_standin=50000.0, decay=1)
        for arm in pc.TURN_ARMS:
            off, _ = compose(arm, diagnostic=True, learner=alone, **turn)
            self.assertEqual((off["turn_l0_bill"], off["turn_compact_floor"]), (0, 0))
            for key, flag in (("turn_l0_bill", "l0_bill"),
                              ("turn_compact_floor", "compact_floor")):
                on, _ = compose(arm, diagnostic=True, learner=alone, **{flag: 1}, **turn)
                self.assertEqual(on[key], 1)
                # The flag is the only difference (03's plugin_config_sha256).
                self.assertEqual({k for k in on if on[k] != off[k]}, {key})
                with self.assertRaisesRegex(ValueError, "diagnostic run only"):
                    compose(arm, learner=alone, **{flag: 1}, **turn)
                for bad in (2, -1, True, 0.5):
                    with self.assertRaisesRegex(ValueError, "0 or 1"):
                        compose(arm, diagnostic=True, learner=alone, **{flag: bad}, **turn)
                with self.assertRaisesRegex(ValueError, "turn arms"):
                    compose("hold", contract=with_qbar(61234.5), diagnostic=True,
                            **{flag: 1})
            # The L0 bill is L0's alone: the shipped five acting levels are refused.
            with self.assertRaisesRegex(ValueError, "turn_acting 1"):
                compose(arm, diagnostic=True, learner=learner, l0_bill=1, **turn)
            both, _ = compose(arm, diagnostic=True, learner=learner, compact_floor=1, **turn)
            self.assertEqual(both["turn_acting"], 5)    # the floor needs no single level
            # merge_charge "rate" contradicts the whole-merge charge.
            with self.assertRaisesRegex(ValueError, "rate"):
                compose(arm, diagnostic=True, learner=alone, l0_bill=1,
                        trainer={**shipped["trainer"], "merge_charge": "rate"}, **turn)
            compose(arm, diagnostic=True, learner=alone, l0_bill=1,
                    trainer={**shipped["trainer"], "merge_charge": "done"}, **turn)
            compose(arm, diagnostic=True, learner=alone, l0_bill=0,
                    trainer={**shipped["trainer"], "merge_charge": "rate"}, **turn)
        for key in ("turn_l0_bill", "turn_compact_floor"):
            self.assertNotIn(key, compose("hold", contract=with_qbar(61234.5))[0])

    def test_the_level_clock_keys(self):
        """turn_periods and turn_slow_explore_decisions (the level clock):
        optional, copied from the turn settings' "plugin" part; both or
        neither; only with decay 0. Without them the config is as before."""
        shipped = json.loads((ROOT / "config" / "turn_settings.json").read_text())
        learner = {**pc.learner_values(shipped), "turn_acting": 3}
        turn = dict(prices=PRICES6, weights_path="/w.bin", seed=4, q_bar_standin=50000.0)
        clock = {"turn_periods": "1:16:64", "turn_slow_explore_decisions": 12}
        for arm in pc.TURN_ARMS:
            plain, _ = compose(arm, diagnostic=True, learner=learner, decay=0, **turn)
            for key in clock:
                self.assertNotIn(key, plain)
            on, _ = compose(arm, diagnostic=True, learner={**learner, **clock}, decay=0, **turn)
            self.assertEqual({key: on[key] for key in clock}, clock)
            self.assertEqual({k: v for k, v in on.items() if k not in clock}, plain)
            with self.assertRaisesRegex(ValueError, "decay 0"):
                compose(arm, diagnostic=True, learner={**learner, **clock}, decay=1, **turn)
            for key in clock:
                with self.assertRaisesRegex(ValueError, "both or neither"):
                    compose(arm, diagnostic=True, learner={**learner, key: clock[key]},
                            decay=0, **turn)

    def test_the_compact_step_flag(self):
        """turn_compact_step (the compact step): optional, 0 or 1, copied from
        the turn settings' "plugin" part; with any decay; alone or with the
        L0 bill and the compact floor. Without it the config is as before."""
        shipped = json.loads((ROOT / "config" / "turn_settings.json").read_text())
        learner = {**pc.learner_values(shipped), "turn_acting": 1}
        turn = dict(prices=PRICES6, weights_path="/w.bin", seed=4, q_bar_standin=50000.0)
        for arm in pc.TURN_ARMS:
            for decay in (0, 1):
                plain, _ = compose(arm, diagnostic=True, learner=learner, decay=decay, **turn)
                self.assertNotIn("turn_compact_step", plain)
                for value in (0, 1):
                    on, _ = compose(arm, diagnostic=True, decay=decay,
                                    learner={**learner, "turn_compact_step": value}, **turn)
                    self.assertEqual(on["turn_compact_step"], value)
                    self.assertEqual({k: v for k, v in on.items() if k != "turn_compact_step"},
                                     plain)
            for bad in (2, -1, True, 0.5, "1"):
                with self.assertRaisesRegex(ValueError, "turn_compact_step must be 0 or 1"):
                    compose(arm, diagnostic=True, decay=0,
                            learner={**learner, "turn_compact_step": bad}, **turn)
            both, _ = compose(arm, diagnostic=True, decay=0, l0_bill=1, compact_floor=1,
                              learner={**learner, "turn_compact_step": 1}, **turn)
            self.assertEqual((both["turn_l0_bill"], both["turn_compact_floor"],
                              both["turn_compact_step"]), (1, 1, 1))

    def test_the_guard_added_flag(self):
        """turn_guard_added (the guard on added work only): optional, 0 or 1,
        copied from the turn settings' "plugin" part; with any decay; alone or
        with the compact step and the L0 bill. Without it the config is as
        before."""
        shipped = json.loads((ROOT / "config" / "turn_settings.json").read_text())
        learner = {**pc.learner_values(shipped), "turn_acting": 1}
        turn = dict(prices=PRICES6, weights_path="/w.bin", seed=4, q_bar_standin=50000.0)
        for arm in pc.TURN_ARMS:
            for decay in (0, 1):
                plain, _ = compose(arm, diagnostic=True, learner=learner, decay=decay, **turn)
                self.assertNotIn("turn_guard_added", plain)
                for value in (0, 1):
                    on, _ = compose(arm, diagnostic=True, decay=decay,
                                    learner={**learner, "turn_guard_added": value}, **turn)
                    self.assertEqual(on["turn_guard_added"], value)
                    self.assertEqual({k: v for k, v in on.items() if k != "turn_guard_added"},
                                     plain)
            for bad in (2, -1, True, 0.5, "1"):
                with self.assertRaisesRegex(ValueError, "turn_guard_added must be 0 or 1"):
                    compose(arm, diagnostic=True, decay=0,
                            learner={**learner, "turn_guard_added": bad}, **turn)
            both, _ = compose(arm, diagnostic=True, decay=0, l0_bill=1,
                              learner={**learner, "turn_compact_step": 1,
                                       "turn_guard_added": 1}, **turn)
            self.assertEqual((both["turn_l0_bill"], both["turn_compact_step"],
                              both["turn_guard_added"]), (1, 1, 1))

    def test_the_l0_explore_own_flag(self):
        """turn_l0_explore_own (L0's own exploration): optional, 0 or 1,
        copied from the turn settings' "plugin" part; 1 needs more than one
        acting level. Without it the config is as before."""
        shipped = json.loads((ROOT / "config" / "turn_settings.json").read_text())
        learner = {**pc.learner_values(shipped), "turn_acting": 4}
        turn = dict(prices=PRICES6, weights_path="/w.bin", seed=4, q_bar_standin=50000.0)
        for arm in pc.TURN_ARMS:
            plain, _ = compose(arm, diagnostic=True, learner=learner, decay=0, **turn)
            self.assertNotIn("turn_l0_explore_own", plain)
            for value in (0, 1):
                on, _ = compose(arm, diagnostic=True, decay=0,
                                learner={**learner, "turn_l0_explore_own": value}, **turn)
                self.assertEqual(on["turn_l0_explore_own"], value)
                self.assertEqual({k: v for k, v in on.items() if k != "turn_l0_explore_own"},
                                 plain)
            for bad in (2, -1, True, 0.5, "1"):
                with self.assertRaisesRegex(ValueError, "turn_l0_explore_own must be 0 or 1"):
                    compose(arm, diagnostic=True, decay=0,
                            learner={**learner, "turn_l0_explore_own": bad}, **turn)
            alone = {**learner, "turn_acting": 1}
            off, _ = compose(arm, diagnostic=True, decay=0,
                             learner={**alone, "turn_l0_explore_own": 0}, **turn)
            self.assertEqual(off["turn_l0_explore_own"], 0)
            with self.assertRaisesRegex(ValueError, "turn_l0_explore_own 1 .* needs turn_acting >= 2"):
                compose(arm, diagnostic=True, decay=0,
                        learner={**alone, "turn_l0_explore_own": 1}, **turn)

    def test_the_deep_explore_trained_flag(self):
        """turn_deep_explore_trained (no random tries for an untrained deep
        level): optional, 0 or 1, copied from the turn settings' "plugin"
        part; 1 needs more than one acting level and the turn_vdn arm.
        Without it the config is as before."""
        shipped = json.loads((ROOT / "config" / "turn_settings.json").read_text())
        learner = {**pc.learner_values(shipped), "turn_acting": 4}
        turn = dict(prices=PRICES6, weights_path="/w.bin", seed=4, q_bar_standin=50000.0)
        key = "turn_deep_explore_trained"
        for arm in pc.TURN_ARMS:
            plain, _ = compose(arm, diagnostic=True, learner=learner, decay=0, **turn)
            self.assertNotIn(key, plain)
            off, _ = compose(arm, diagnostic=True, decay=0, learner={**learner, key: 0}, **turn)
            self.assertEqual(off[key], 0)
            self.assertEqual({k: v for k, v in off.items() if k != key}, plain)
            for bad in (2, -1, True, 0.5, "1"):
                with self.assertRaisesRegex(ValueError, f"{key} must be 0 or 1"):
                    compose(arm, diagnostic=True, decay=0, learner={**learner, key: bad}, **turn)
            if arm == "turn_vdn":
                on, _ = compose(arm, diagnostic=True, decay=0, learner={**learner, key: 1}, **turn)
                self.assertEqual(on[key], 1)
                self.assertEqual({k: v for k, v in on.items() if k != key}, plain)
                alone = {**learner, "turn_acting": 1, key: 1}
                with self.assertRaisesRegex(ValueError, f"{key} 1 .* needs turn_acting >= 2 and the turn_vdn arm"):
                    compose(arm, diagnostic=True, decay=0, learner=alone, **turn)
            else:
                with self.assertRaisesRegex(ValueError, f"{key} 1 .* needs turn_acting >= 2 and the turn_vdn arm"):
                    compose(arm, diagnostic=True, decay=0, learner={**learner, key: 1}, **turn)

    def test_the_hold_ref_flag(self):
        """turn_hold_ref (moves scored against hold): optional, 0 or 1,
        copied from the turn settings' "plugin" part; 1 needs the turn_vdn
        arm. Without it the config is as before."""
        shipped = json.loads((ROOT / "config" / "turn_settings.json").read_text())
        learner = {**pc.learner_values(shipped), "turn_acting": 4}
        turn = dict(prices=PRICES6, weights_path="/w.bin", seed=4, q_bar_standin=50000.0)
        key = "turn_hold_ref"
        for arm in pc.TURN_ARMS:
            plain, _ = compose(arm, diagnostic=True, learner=learner, decay=0, **turn)
            self.assertNotIn(key, plain)
            off, _ = compose(arm, diagnostic=True, decay=0, learner={**learner, key: 0}, **turn)
            self.assertEqual(off[key], 0)
            self.assertEqual({k: v for k, v in off.items() if k != key}, plain)
            for bad in (2, -1, True, 0.5, "1"):
                with self.assertRaisesRegex(ValueError, f"{key} must be 0 or 1"):
                    compose(arm, diagnostic=True, decay=0, learner={**learner, key: bad}, **turn)
            if arm == "turn_vdn":
                on, _ = compose(arm, diagnostic=True, decay=0, learner={**learner, key: 1}, **turn)
                self.assertEqual(on[key], 1)
                self.assertEqual({k: v for k, v in on.items() if k != key}, plain)
            else:
                with self.assertRaisesRegex(ValueError, f"{key} 1 .* needs the turn_vdn arm"):
                    compose(arm, diagnostic=True, decay=0, learner={**learner, key: 1}, **turn)

    def test_the_heads_keys(self):
        """turn_heads, turn_head_turns, turn_head_agree (bootstrapped heads):
        optional, copied from the turn settings' "plugin" part; heads above 1
        need the turn_vdn arm, the clock, L0's own coin, no
        turn_deep_explore_trained and turn_head_turns; the two others need
        heads above 1. Without them the config is as before."""
        shipped = json.loads((ROOT / "config" / "turn_settings.json").read_text())
        learner = {**pc.learner_values(shipped), "turn_acting": 4, "turn_periods": "1:4:4:4",
                   "turn_slow_explore_decisions": 50, "turn_l0_explore_own": 1}
        turn = dict(prices=PRICES6, weights_path="/w.bin", seed=4, q_bar_standin=50000.0)
        heads = {"turn_heads": 8, "turn_head_turns": 32}
        keys = ("turn_heads", "turn_head_turns", "turn_head_agree")
        plain, _ = compose("turn_vdn", diagnostic=True, learner=learner, decay=0, **turn)
        for key in keys:
            self.assertNotIn(key, plain)
        on, _ = compose("turn_vdn", diagnostic=True, decay=0, learner={**learner, **heads}, **turn)
        self.assertEqual((on["turn_heads"], on["turn_head_turns"]), (8, 32))
        self.assertNotIn("turn_head_agree", on)
        self.assertEqual({k: v for k, v in on.items() if k not in keys}, plain)
        agree, _ = compose("turn_vdn", diagnostic=True, decay=0,
                           learner={**learner, **heads, "turn_head_agree": 0.75}, **turn)
        self.assertEqual(agree["turn_head_agree"], 0.75)
        one, _ = compose("turn_vdn", diagnostic=True, decay=0,
                         learner={**learner, "turn_heads": 1}, **turn)
        self.assertEqual(one["turn_heads"], 1)
        refused = [
            ({"turn_heads": 0}, "whole number"), ({"turn_heads": True}, "whole number"),
            ({"turn_heads": 8.0}, "whole number"),
            ({"turn_heads": 8}, "turn_head_turns"),
            ({**heads, "turn_head_turns": 0}, "turn_head_turns"),
            ({**heads, "turn_head_agree": 1.5}, "turn_head_agree"),
            ({**heads, "turn_head_agree": True}, "turn_head_agree"),
            ({"turn_head_turns": 32}, "need turn_heads above 1"),
            ({"turn_heads": 1, "turn_head_agree": 0.5}, "need turn_heads above 1"),
            ({**heads, "turn_l0_explore_own": 0}, "turn_l0_explore_own 1"),
            ({**heads, "turn_deep_explore_trained": 1}, "turn_deep_explore_trained 0"),
            ({**heads, "turn_periods": None, "turn_slow_explore_decisions": None}, "level clock")]
        for changes, why in refused:
            with self.assertRaisesRegex(ValueError, why, msg=changes):
                compose("turn_vdn", diagnostic=True, decay=0, learner={**learner, **changes}, **turn)

    def test_the_level_reads_flag(self):
        """LEVEL_READS: every arm's level_reads, 0 by default; 1 only for the
        hold and turn arms, in any run (logging only); the hold arm's window,
        level_reads_ops, required with it and refused anywhere else. The
        flag (and the window) is the only difference it makes."""
        shipped = json.loads((ROOT / "config" / "turn_settings.json").read_text())
        turn = dict(prices=PRICES6, learner=pc.learner_values(shipped),
                    weights_path="/w.bin", seed=4, q_bar_standin=50000.0, decay=1,
                    diagnostic=True)
        common = dict(contract=with_qbar(61234.5))
        for arm, sources in (("hold", common), ("turn_vdn", turn)):
            self.assertEqual(compose(arm, **sources)[0]["level_reads"], 0, arm)
        hold_off, _ = compose("hold", **common)
        hold_on, _ = compose("hold", level_reads=1, level_reads_ops=64000, **common)
        self.assertEqual({k for k in hold_on if hold_on.get(k) != hold_off.get(k)},
                         {"level_reads", "level_reads_ops"})
        self.assertEqual((hold_on["level_reads"], hold_on["level_reads_ops"]), (1, 64000))
        self.assertNotIn("level_reads_ops", hold_off)
        # With a scheduled change too (the step-response arm).
        hold_step, _ = compose("hold", diagnostic=True, apply_at_op=2900000,
                               apply_m="1:1:2:1", level_reads=1, level_reads_ops=64000,
                               **common)
        self.assertEqual((hold_step["apply_at_op"], hold_step["level_reads"]), (2900000, 1))
        for arm in pc.TURN_ARMS:
            off, _ = compose(arm, **turn)
            on, _ = compose(arm, level_reads=1, **turn)
            self.assertEqual({k for k in on if on[k] != off[k]}, {"level_reads"})
            self.assertNotIn("level_reads_ops", on)
            with self.assertRaisesRegex(ValueError, "a turn arm's window is its turn"):
                compose(arm, level_reads=1, level_reads_ops=64000, **turn)
        for bad in (2, -1, True, 0.5):
            with self.assertRaisesRegex(ValueError, "level_reads must be 0 or 1"):
                compose("hold", level_reads=bad, **common)
        for bad in (None, 999, 0, True, 64000.0):
            with self.assertRaisesRegex(ValueError, "needs level_reads_ops"):
                compose("hold", level_reads=1, level_reads_ops=bad, **common)
        with self.assertRaisesRegex(ValueError, "the hold arm with level_reads 1"):
            compose("hold", level_reads_ops=64000, **common)

    def test_the_hold_arms_scheduled_change(self):
        """The step-response arm (owner, 2026-10-07): hold only, diagnostic
        only, apply_at_op with apply_m, apply_k0 optional; none by default."""
        common = dict(contract=with_qbar(61234.5))
        hold, _ = compose("hold", **common)
        for key in ("apply_at_op", "apply_m", "apply_k0"):
            self.assertNotIn(key, hold)
        hold, _ = compose("hold", diagnostic=True, apply_at_op=2900000,
                          apply_m="1:1:2:1", **common)
        self.assertEqual((hold["apply_at_op"], hold["apply_m"]),
                         (2900000, "1:1:2:1"))
        self.assertNotIn("apply_k0", hold)
        hold, _ = compose("hold", diagnostic=True, apply_at_op=5,
                          apply_m="1:1:2:1", apply_k0=4, **common)
        self.assertEqual(hold["apply_k0"], 4)
        refusals = [
            (dict(apply_at_op=5, apply_m="1:2"), "diagnostic run only"),
            (dict(diagnostic=True, apply_at_op=5), "needs apply_at_op and apply_m"),
            (dict(diagnostic=True, apply_m="1:2"), "needs apply_at_op and apply_m"),
            (dict(diagnostic=True, apply_at_op=0, apply_m="1:2"), "positive integer"),
            (dict(diagnostic=True, apply_at_op=5, apply_m="2:1"), "L0's 1"),
            (dict(diagnostic=True, apply_at_op=5, apply_m="1:x"), "separated numbers"),
            (dict(diagnostic=True, apply_at_op=5, apply_m="1:2", apply_k0=0),
             "apply_k0 must be a positive integer"),
        ]
        for changes, message in refusals:
            with self.subTest(changes=changes), \
                    self.assertRaisesRegex(ValueError, message):
                compose("hold", **common, **changes)
        with self.assertRaisesRegex(ValueError, "hold only"):
            compose("turn_vdn", diagnostic=True, apply_at_op=5, apply_m="1:2")

    def test_the_hold_arms_schedule(self):
        """The K-step batch's multi-change runs (owner, 2026-10-21): hold
        only, diagnostic only, ';'-separated op|m|k0 entries with rising ops,
        in place of the single change."""
        common = dict(contract=with_qbar(61234.5))
        text = "10000000|1:1:1|8;12500000|1:1:1|0;20000000|1:1:2|3"
        hold, _ = compose("hold", diagnostic=True, apply_schedule=text, **common)
        self.assertEqual(hold["apply_schedule"], text)
        for key in ("apply_at_op", "apply_m", "apply_k0"):
            self.assertNotIn(key, hold)
        refusals = [
            (dict(apply_schedule=text), "diagnostic run only"),
            (dict(diagnostic=True, apply_schedule=text, apply_at_op=5),
             "replaces apply_at_op"),
            (dict(diagnostic=True, apply_schedule="5|1:1"), "is not op|m|k0"),
            (dict(diagnostic=True, apply_schedule="0|1:1|4"), "above 0"),
            (dict(diagnostic=True, apply_schedule="5|1:1|4;5|1:1|6"), "above 5"),
            (dict(diagnostic=True, apply_schedule="5|1:1|4;3|1:1|6"), "above 5"),
            (dict(diagnostic=True, apply_schedule="5|2:1|4"), "L0's 1"),
            (dict(diagnostic=True, apply_schedule="5|1:1|-1"), "k0 '-1'"),
        ]
        for changes, message in refusals:
            with self.subTest(changes=changes), \
                    self.assertRaisesRegex(ValueError, message):
                compose("hold", **common, **changes)
        with self.assertRaisesRegex(ValueError, "hold only"):
            compose("turn_vdn", diagnostic=True, apply_schedule=text)

    def test_the_hold_arms_k0_cap(self):
        """hold_k0_cap stands in for D-18's k0_cap on the hold arm of a
        diagnostic run (the scheduled triggers' bound), placeholders or not."""
        common = dict(contract=with_qbar(61234.5))
        bounds = {k: v for k, v in BOUNDS.items() if k != "k0_cap"}
        hold, filled = compose("hold", diagnostic=True, hold_k0_cap=19,
                               bounds=bounds, **common)
        self.assertEqual(hold["k0_cap"], 19)
        self.assertNotIn("k0_cap", filled)
        hold, filled = compose("hold", diagnostic=True, hold_k0_cap=19,
                               bounds={}, placeholders=True, **common)
        self.assertEqual(hold["k0_cap"], 19)
        self.assertNotIn("k0_cap", filled)
        self.assertIn("k0_min", filled)
        for changes, message in [
                (dict(hold_k0_cap=19), "diagnostic run only"),
                (dict(diagnostic=True, hold_k0_cap=1), ">= 2"),
                (dict(diagnostic=True, hold_k0_cap=True), ">= 2")]:
            with self.subTest(changes=changes), \
                    self.assertRaisesRegex(ValueError, message):
                compose("hold", **common, **changes)
        with self.assertRaisesRegex(ValueError, "diagnostic run only"):
            compose("turn_vdn", diagnostic=True, hold_k0_cap=19, **common)

    def test_turn_vdn_refuses_cost_model_1_prices_and_missing_keys(self):
        learner = pc.learner_values(SHIPPED_TURN)
        with self.assertRaisesRegex(ValueError, "schema 6"):
            compose("turn_vdn", contract=with_qbar(61234.5), learner=learner,
                    weights_path="/w.bin", seed=1, decay=1)
        with self.assertRaisesRegex(ValueError, "weights_path"):
            compose("turn_vdn", contract=with_qbar(61234.5), prices=PRICES6,
                    diagnostic=True, learner=learner, seed=1, decay=1)
        broken = json.loads(json.dumps(PRICES6))
        del broken["kappa"]["B"]["put"]
        with self.assertRaisesRegex(ValueError, "kappa.B.put"):
            compose("turn_vdn", contract=with_qbar(61234.5), prices=broken,
                    diagnostic=True, learner=learner, weights_path="/w.bin",
                    seed=1, decay=1)
        for retired in ("rules", "prior", "learned", "learned2", "turn"):
            with self.assertRaisesRegex(ValueError, "no plugin mode"):
                compose(retired, contract=with_qbar(61234.5))

    def test_hold_needs_no_rules(self):
        config, _ = compose("hold", contract=with_qbar(1.0))
        self.assertEqual(config["mode"], "hold-only")
        self.assertNotIn("rules", config)

    def test_every_missing_value_is_named(self):
        bounds = {**BOUNDS, "epsilon": None, "k0_cap": None}
        with self.assertRaises(ValueError) as caught:
            compose(bounds=bounds, settings={}, prices=None,
                    contract=with_qbar(None))
        message = str(caught.exception)
        for name in ("epsilon (D-18", "k0_cap (D-18", "b_max (Gate N3",
                     "q_bar (contract",
                     "c_w (prices", "c_sk (prices", "c_open (prices"):
            self.assertIn(name, message)

    def test_refusals(self):
        cases = [
            ({"prices": {**PRICES, "schema": 1}}, "per core-second"),
            ({"prices": {**PRICES, "schema": 2}}, "reopens apart"),
            # D-21: a schema-3 file has no reopen-time reference.
            ({"prices": {**PRICES, "schema": 3}}, "reopen-time reference"),
            ({"prices": {k: v for k, v in PRICES.items()
                         if k != "reopen_timer"}}, "reopen_timer"),
            ({"prices": {k: v for k, v in PRICES.items() if k != "c_open"}},
             "c_open"),
            ({"prices": {**PRICES, "c_f": 0}}, "positive money price"),
            ({"bounds": {**BOUNDS, "alpha": "1.5"}}, "finite number"),
            ({"bounds": {**BOUNDS, "alpha": float("nan")}}, "finite number"),
        ]
        for changes, message in cases:
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError) as caught:
                    compose(contract=with_qbar(1.0), **changes)
                self.assertIn(message, str(caught.exception))
        with self.assertRaises(ValueError):
            compose("native")

    def test_placeholders_fill_only_what_is_missing_and_say_so(self):
        config, filled = compose(bounds={**BOUNDS, "epsilon": None},
                                 settings={}, contract=with_qbar(None),
                                 placeholders=True)
        self.assertEqual(config["epsilon"], pc.PLACEHOLDERS["epsilon"])
        self.assertEqual(config["alpha"], BOUNDS["alpha"])
        self.assertEqual(config["c_w"], PRICES["c_w"])
        self.assertEqual(filled, sorted(["epsilon", "b_max", "q_bar"]))

    def test_the_smoke_config_agrees_with_the_plugin_fixture(self):
        """The hold arm's smoke config, from nothing but placeholders, holds
        every key of the file config_test.cc parses (the retired rules arm's,
        kept for the plugin's own tests) but the rules ones, with the same
        values: composer and plugin stay in lockstep."""
        config, _ = compose(bounds={}, settings={}, prices=None,
                            contract=with_qbar(None), placeholders=True,
                            decision_log="decisions.jsonl",
                            transition_log="transitions.jsonl")
        fixture = json.loads(SMOKE_FIXTURE.read_text())
        rules = {k for k in fixture if k == "rules" or k.startswith("rule_")}
        self.assertEqual(set(config), set(fixture) - rules)
        self.assertEqual({k: v for k, v in fixture.items() if k not in rules},
                         {**config, "mode": fixture["mode"]})

    def test_stage1_and_stage2_turn_flags(self):
        """turn_deep_clean_masks, turn_target_rungs and turn_deep_switch_margin:
        passed through when valid, omitted when absent, refused on invalid combos."""
        base_learner = dict(pc.learner_values(SHIPPED_TURN),
                            turn_acting=4, turn_periods="1:4:4:4",
                            turn_slow_explore_decisions=4)
        common = dict(contract=with_qbar(61234.5), prices=PRICES6,
                      diagnostic=True, weights_path="/w.bin", seed=1, decay=0)
        # Default-off: none of the new keys emitted
        plain, _ = compose("turn_vdn", learner=base_learner, **common)
        for key in ("turn_deep_clean_masks", "turn_target_rungs", "turn_deep_switch_margin"):
            self.assertNotIn(key, plain)
        # Stage 1 + Stage 2 enabled cleanly
        on, _ = compose("turn_vdn",
                        learner={**base_learner, "turn_deep_clean_masks": 1,
                                 "turn_target_rungs": 1, "turn_deep_switch_margin": 0.15},
                        **common)
        self.assertEqual(on["turn_deep_clean_masks"], 1)
        self.assertEqual(on["turn_target_rungs"], 1)
        self.assertEqual(on["turn_deep_switch_margin"], 0.15)
        # Refusals
        bad_cases = [
            ({**base_learner, "turn_deep_clean_masks": 2}, 0, "0 or 1"),
            ({**base_learner, "turn_target_rungs": 2}, 0, "0 or 1"),
            ({**base_learner, "turn_deep_switch_margin": 0.1}, 0, "turn_target_rungs 1"),
            ({**base_learner, "turn_target_rungs": 0, "turn_deep_switch_margin": 0.1}, 0, "turn_target_rungs 1"),
            ({**base_learner, "turn_target_rungs": 1, "turn_deep_switch_margin": -0.1}, 0, ">= 0"),
            ({**base_learner, "turn_target_rungs": 1, "turn_acting": 1, "turn_periods": "1"}, 0, "turn_acting >= 2"),
            ({**base_learner, "turn_target_rungs": 1, "turn_l0_explore_own": 1,
              "turn_heads": 4, "turn_head_turns": 8}, 0, "turn_heads 1"),
            ({k: v for k, v in base_learner.items()
              if k not in ("turn_periods", "turn_slow_explore_decisions")}
             | {"turn_target_rungs": 1}, 0, "turn_periods"),
            ({**base_learner, "turn_target_rungs": 1}, 1, "decay 0"),
        ]
        for learner, dec, msg in bad_cases:
            with self.subTest(msg=msg):
                with self.assertRaisesRegex(ValueError, msg):
                    compose("turn_vdn", learner=learner,
                            **{**common, "decay": dec})

    def test_the_l0_target_rung_keys(self):
        """turn_l0_target_rungs and turn_l0_switch_margin: absent by default;
        L0 alone (acting 1) or with the deep levels on target rungs; refused
        with a deep net, heads, decay, the prior or L0's old bill."""
        l0_only = dict(pc.learner_values(SHIPPED_TURN), turn_acting=1, turn_periods="1",
                       turn_slow_explore_decisions=1)
        unified = dict(pc.learner_values(SHIPPED_TURN), turn_acting=4, turn_periods="1:4:8:8",
                       turn_slow_explore_decisions=4, turn_target_rungs=1, turn_deep_switch_margin=0.2)
        common = dict(contract=with_qbar(61234.5), prices=PRICES6,
                      diagnostic=True, weights_path="/w.bin", seed=1, decay=0)
        plain, _ = compose("turn_vdn", learner=l0_only, **common)
        for key in ("turn_l0_target_rungs", "turn_l0_switch_margin"):
            self.assertNotIn(key, plain)
        off, _ = compose("turn_vdn", learner={**l0_only, "turn_l0_target_rungs": 0}, **common)
        self.assertEqual(off["turn_l0_target_rungs"], 0)
        self.assertNotIn("turn_l0_switch_margin", off)
        for learner in (l0_only, unified):
            on, _ = compose("turn_vdn", learner={**learner, "turn_l0_target_rungs": 1,
                                                 "turn_l0_switch_margin": 0.2}, **common)
            self.assertEqual(on["turn_l0_target_rungs"], 1)
            self.assertEqual(on["turn_l0_switch_margin"], 0.2)
        bare, _ = compose("turn_vdn", learner={**l0_only, "turn_l0_target_rungs": 1}, **common)
        self.assertNotIn("turn_l0_switch_margin", bare)
        four = dict(pc.learner_values(SHIPPED_TURN), turn_acting=4, turn_periods="1:4:8:8",
                    turn_slow_explore_decisions=4)
        bad_cases = [
            ({**l0_only, "turn_l0_target_rungs": 2}, {}, "0 or 1"),
            ({**l0_only, "turn_l0_target_rungs": True}, {}, "0 or 1"),
            ({**l0_only, "turn_l0_switch_margin": 0.2}, {}, "turn_l0_target_rungs 1"),
            ({**l0_only, "turn_l0_target_rungs": 0, "turn_l0_switch_margin": 0.2}, {}, "turn_l0_target_rungs 1"),
            ({**l0_only, "turn_l0_target_rungs": 1, "turn_l0_switch_margin": -0.1}, {}, ">= 0"),
            ({**four, "turn_l0_target_rungs": 1}, {}, "its weights hold no network"),
            ({**l0_only, "turn_l0_target_rungs": 1}, {"decay": 1}, "decay 0"),
            ({**l0_only, "turn_l0_target_rungs": 1}, {"prior": 1}, "prior 0"),
            ({**l0_only, "turn_l0_target_rungs": 1}, {"l0_bill": 1}, "l0_bill 0"),
            ({k: v for k, v in l0_only.items() if k not in ("turn_periods", "turn_slow_explore_decisions")}
             | {"turn_l0_target_rungs": 1}, {}, "turn_periods"),
        ]
        for learner, extra, msg in bad_cases:
            with self.subTest(msg=msg):
                with self.assertRaisesRegex(ValueError, msg):
                    compose("turn_vdn", learner=learner, **{**common, **extra})


if __name__ == "__main__":
    unittest.main()
