"""The turn mode's two value functions (learner/turn_model.py; the design's
§8, §9 and stage 1's list): a cold net ties every action, so greedy holds;
the factored arm's argmax respects the masks and its Q centres each head over
the allowed actions; a VDN agent's choice depends only on its own view, the
team value and the target add the agents' values, and one transition moves
every agent's weights; and both arms' exports compute in the plugin's
arithmetic (turn_weights.forward, which the C++ golden test pins) what torch
computes. With bootstrapped heads: one body and several heads per deep level,
each head starting at its own fixed random prior that no training touches,
and an export that folds each prior into its head's plain net."""

import math
import random
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import torch
except ImportError:  # the prime's system python; the workers' venv has it
    torch = None

if torch is not None:
    from learner import turn_model as TM  # noqa: E402
from learner import turn_weights as TW  # noqa: E402

ACTING = 5
N_IN = 35


def randomise(model, seed=1):
    g = torch.Generator().manual_seed(seed)
    with torch.no_grad():
        for p in model.parameters():
            p.copy_(torch.randn(p.shape, generator=g, dtype=torch.float64) * 0.4)


def no_grad(test):
    def run(self):
        with torch.no_grad():
            test(self)
    run.__name__ = test.__name__
    return run


def all_allowed(batch=1):
    return torch.ones(batch, ACTING, 4, dtype=torch.bool)


@unittest.skipIf(torch is None, "needs torch")
class ColdStartTest(unittest.TestCase):
    @no_grad
    def test_every_action_ties_and_greedy_holds(self):
        for arch in ("factored", "vdn"):
            model = TM.make(arch, ACTING)
            x = torch.randn(3, N_IN, dtype=torch.float64)
            self.assertEqual(float(model.scores(x).detach().abs().max()), 0.0, arch)
            self.assertEqual(TM.greedy(model, x, all_allowed(3)).tolist(),
                             [[0] * ACTING] * 3, arch)


def l0_prior(values, batch=1):
    """[B, acting, 4]: `values` at L0, 0 elsewhere (the trainer's prior_q)."""
    out = torch.zeros(batch, ACTING, 4, dtype=torch.float64)
    out[:, 0, :] = torch.tensor(values, dtype=torch.float64)
    return out


@unittest.skipIf(torch is None, "needs torch")
class PriorTest(unittest.TestCase):
    """turn_prior: Q = net - prior, the plugin's greedy choice of L0's scores
    less the prior; the factored arm's prior centred over the allowed
    actions like its advantages."""
    @no_grad
    def test_cold_greedy_follows_the_prior_within_the_masks(self):
        for arch in ("factored", "vdn"):
            model = TM.make(arch, ACTING)
            x = torch.randn(1, N_IN, dtype=torch.float64)
            prior = l0_prior([0.0, 2.0, 0.0, -3.0])       # expand cheapest
            got = TM.greedy(model, x, all_allowed(), prior)[0].tolist()
            self.assertEqual(got, [3] + [0] * (ACTING - 1), arch)
            masks = all_allowed()
            masks[0, 0, 3] = False                      # expand masked: hold (0 ties defer)
            self.assertEqual(TM.greedy(model, x, masks, prior)[0, 0].item(), 0, arch)
            prior = l0_prior([0.0, -1.0, 0.0, 2.0])     # compact cheapest
            self.assertEqual(TM.greedy(model, x, all_allowed(), prior)[0, 0].item(), 1, arch)

    @no_grad
    def test_joint_less_the_prior_term(self):
        x = torch.randn(4, N_IN, dtype=torch.float64)
        a = torch.tensor([[3, 0, 2, 0, 1], [1, 2, 0, 0, 0], [0, 1, 1, 3, 0], [3, 0, 0, 0, 0]])
        masks = all_allowed(4)
        masks[:, 0, 2] = False
        p = [0.5, -1.5, 4.0, 2.0]
        prior = l0_prior(p, 4)
        for arch in ("factored", "vdn"):
            model = TM.make(arch, ACTING)
            randomise(model, 3)
            q = model.joint(x, a, masks)
            got = TM.joint_prior(model, x, a, masks, prior)
            self.assertTrue(torch.equal(TM.joint_prior(model, x, a, masks, None), q))
            for b in range(4):
                taken = p[a[b, 0]]
                if arch == "factored":     # centred over L0's allowed actions
                    taken -= (p[0] + p[1] + p[3]) / 3
                self.assertAlmostEqual(float(got[b]), float(q[b]) - taken, places=12)
            # greedy of (scores - prior) maximises joint_prior over L0's action
            best = TM.greedy(model, x, masks, prior)
            for b in range(4):
                values = []
                for act in (0, 1, 3):
                    aa = best[b:b + 1].clone()
                    aa[0, 0] = act
                    values.append(float(TM.joint_prior(model, x[b:b + 1], aa,
                                                       masks[b:b + 1], prior[b:b + 1])[0]))
                self.assertAlmostEqual(max(values), float(TM.joint_prior(
                    model, x[b:b + 1], best[b:b + 1], masks[b:b + 1], prior[b:b + 1])[0]),
                    places=12)


@unittest.skipIf(torch is None, "needs torch")
class FactoredTest(unittest.TestCase):
    @no_grad
    def test_argmax_respects_the_masks(self):
        model = TM.make("factored", ACTING)
        with torch.no_grad():
            bias = model.net[-1].bias
            bias[1 + 4 * 2 + 3] = 5.0   # level 2 prefers expand
            bias[1 + 4 * 2 + 1] = 2.0   # then compact
        x = torch.zeros(1, N_IN, dtype=torch.float64)
        masks = all_allowed()
        self.assertEqual(TM.greedy(model, x, masks)[0, 2].item(), 3)
        masks[0, 2, 3] = False
        self.assertEqual(TM.greedy(model, x, masks)[0, 2].item(), 1)
        masks[0, 2, 1] = False
        self.assertEqual(TM.greedy(model, x, masks)[0, 2].item(), 0)

    @no_grad
    def test_q_is_v_plus_heads_centred_over_the_allowed_actions(self):
        model = TM.make("factored", ACTING)
        randomise(model)
        x = torch.randn(2, N_IN, dtype=torch.float64)
        masks = all_allowed(2)
        masks[0, 1, 2] = False
        masks[1, 4, 1:] = False          # hold only: the level adds nothing
        actions = torch.tensor([[1, 3, 0, 2, 0], [0, 0, 1, 1, 0]])
        q = model.joint(x, actions, masks)
        v, a = model.heads(x)
        for b in range(2):
            want = float(v[b])
            for i in range(ACTING):
                allowed = [float(a[b, i, k]) for k in range(4) if masks[b, i, k]]
                want += float(a[b, i, actions[b, i]]) - sum(allowed) / len(allowed)
            self.assertAlmostEqual(float(q[b]), want, places=12)


@unittest.skipIf(torch is None, "needs torch")
class VdnTest(unittest.TestCase):
    @no_grad
    def test_each_agent_sees_only_its_own_view(self):
        model = TM.make("vdn", ACTING)
        randomise(model, 2)
        x = torch.randn(1, N_IN, dtype=torch.float64)
        base = model.scores(x)
        for level in range(ACTING):
            outside = [j for j in range(N_IN) if j not in TW.vdn_view(level, ACTING)]
            y = x.clone()
            y[0, outside] += 3.0
            self.assertTrue(torch.equal(model.scores(y)[0, level], base[0, level]), level)
            inside = [j for j in TW.vdn_view(level, ACTING) if j >= 0]
            y = x.clone()
            y[0, inside] += 3.0
            self.assertFalse(torch.equal(model.scores(y)[0, level], base[0, level]), level)

    @no_grad
    def test_team_value_and_target_add_the_agents_values(self):
        model = TM.make("vdn", ACTING)
        randomise(model, 3)
        x = torch.randn(2, N_IN, dtype=torch.float64)
        actions = torch.tensor([[1, 0, 2, 3, 0], [0, 3, 3, 1, 2]])
        q = model.scores(x)
        team = model.joint(x, actions, all_allowed(2))
        for b in range(2):
            self.assertAlmostEqual(float(team[b]),
                                   sum(float(q[b, i, actions[b, i]]) for i in range(ACTING)),
                                   places=12)
        # The bootstrap: each agent's greedy allowed choice, summed.
        masks = all_allowed(2)
        masks[0, 0, :] = torch.tensor([True, False, False, False])
        a_star = TM.greedy(model, x, masks)
        self.assertEqual(a_star[0, 0].item(), 0)
        boot = model.joint(x, a_star, masks)
        best = q.masked_fill(~masks, float("-inf")).max(-1).values.sum(-1)
        self.assertTrue(torch.allclose(boot, best))

    def test_one_transition_moves_every_agents_weights(self):
        model = TM.make("vdn", ACTING)
        before = [[p.clone() for p in net.parameters()] for net in model.nets]
        opt = torch.optim.Adam(model.parameters(), lr=1e-2)
        x = torch.randn(1, N_IN, dtype=torch.float64)
        q = model.joint(x, torch.tensor([[1, 2, 0, 3, 1]]), all_allowed())
        loss = torch.nn.functional.huber_loss(q, torch.tensor([1.0], dtype=torch.float64))
        opt.zero_grad()
        loss.backward()
        opt.step()
        for level, net in enumerate(model.nets):
            moved = any(not torch.equal(p, b) for p, b in zip(net.parameters(), before[level]))
            self.assertTrue(moved, level)


def train_hold_only(model, target=-0.5, steps=20, seed=6):
    """Gradient steps on every level's hold alone toward a value below 0, as
    a level whose tries are all dropped trains (turn_deep_explore_trained)."""
    g = torch.Generator().manual_seed(seed)
    opt = torch.optim.Adam(model.parameters(), lr=1e-2)
    for _ in range(steps):
        x = torch.randn(4, N_IN, generator=g, dtype=torch.float64)
        q = model.joint(x, torch.zeros(4, ACTING, dtype=torch.long), all_allowed(4))
        loss = torch.nn.functional.huber_loss(
            q, torch.full((4,), target * ACTING, dtype=torch.float64))
        opt.zero_grad()
        loss.backward()
        opt.step()
    return torch.randn(3, N_IN, generator=g, dtype=torch.float64)


@unittest.skipIf(torch is None, "needs torch")
class HoldRefTest(unittest.TestCase):
    """hold_ref (the plugin's turn_hold_ref): each agent's output 0 is hold's
    value and each other output that move's difference from hold, so a move
    no gradient step has reached scores exactly hold's value."""

    def test_without_it_an_untried_move_beats_a_hold_below_0(self):
        """The tie it removes: hold trained below 0, every other move still at
        exactly 0, so greedy takes the first allowed one, compact."""
        model = TM.make("vdn", ACTING)
        x = train_hold_only(model)
        with torch.no_grad():
            s = model.scores(x)
            self.assertTrue(bool((s[..., 0] < 0).all()))
            self.assertEqual(float(s[..., 1:].abs().max()), 0.0)
            self.assertEqual(TM.greedy(model, x, all_allowed(3)).tolist(), [[1] * ACTING] * 3)

    def test_an_untried_move_scores_holds_value_and_greedy_holds(self):
        model = TM.make("vdn", ACTING, hold_ref=True)
        with torch.no_grad():
            cold = torch.randn(2, N_IN, dtype=torch.float64)
            self.assertEqual(float(model.scores(cold).abs().max()), 0.0)
        x = train_hold_only(model)
        with torch.no_grad():
            s = model.scores(x)
            self.assertTrue(bool((s[..., 0] < 0).all()))
            for a in range(1, 4):
                self.assertTrue(torch.equal(s[..., a], s[..., 0]), a)
            self.assertEqual(TM.greedy(model, x, all_allowed(3)).tolist(), [[0] * ACTING] * 3)
            # The target's best next move is hold too, valued at hold's value.
            a_star = TM.greedy(model, x, all_allowed(3))
            self.assertTrue(torch.equal(model.joint(x, a_star, all_allowed(3)),
                                        s[..., 0].sum(-1)))

    def test_a_try_moves_only_that_moves_difference(self):
        """A step on one level's move changes that move's difference and
        hold's value; the moves still untried keep scoring hold's value."""
        model = TM.make("vdn", ACTING, hold_ref=True)
        x = train_hold_only(model)
        opt = torch.optim.Adam(model.parameters(), lr=1e-2)
        tried = torch.zeros(1, ACTING, dtype=torch.long)
        tried[0, 3] = 3  # L3 tries up (expand); every other level holds
        q = model.joint(x[:1], tried, all_allowed())
        loss = torch.nn.functional.huber_loss(q, q.detach() + 1.0)
        opt.zero_grad()
        loss.backward()
        opt.step()
        with torch.no_grad():
            s = model.scores(x)
            self.assertFalse(torch.equal(s[:, 3, 3], s[:, 3, 0]))
            for a in (1, 2):
                self.assertTrue(torch.equal(s[:, 3, a], s[:, 3, 0]), a)
            for level in (0, 1, 2, 4):
                for a in range(1, 4):
                    self.assertTrue(torch.equal(s[:, level, a], s[:, level, 0]), (level, a))

    @no_grad
    def test_it_reads_the_same_outputs_differently(self):
        """Same weights: hold's score unchanged, move a = out_0 + out_a."""
        plain, ref = TM.make("vdn", ACTING), TM.make("vdn", ACTING, hold_ref=True)
        randomise(plain, 8)
        ref.load_state_dict(plain.state_dict())
        x = torch.randn(2, N_IN, dtype=torch.float64)
        out, s = plain.scores(x), ref.scores(x)
        self.assertTrue(torch.equal(s[..., 0], out[..., 0]))
        self.assertTrue(torch.allclose(s[..., 1:], out[..., :1] + out[..., 1:]))

    def test_only_the_vdn_arm(self):
        with self.assertRaisesRegex(ValueError, "needs turn_arch vdn"):
            TM.make("factored", ACTING, hold_ref=True)

    @no_grad
    def test_export_computes_what_torch_computes(self):
        rng = random.Random(9)
        model = TM.make("vdn", ACTING, hold_ref=True)
        randomise(model, 10)
        mean = [rng.uniform(-1, 1) for _ in range(N_IN)]
        scale = [rng.uniform(0.5, 2) for _ in range(N_IN)]
        w = TW.decode(TW.encode(TM.export(model, 7, mean, scale, 5.0)))
        for _ in range(5):
            x = [rng.uniform(-12, 12) for _ in range(N_IN)]
            xs = TM.scale_inputs(torch.tensor([x], dtype=torch.float64),
                                 torch.tensor(mean, dtype=torch.float64),
                                 torch.tensor(scale, dtype=torch.float64), 5.0)
            ours = TW.forward(w, x, hold_ref=True)
            plain = TW.forward(w, x)
            theirs = model.scores(xs)[0]
            for i in range(ACTING):
                self.assertEqual(ours[i][0], plain[i][0])
                for k in range(4):
                    self.assertTrue(math.isclose(ours[i][k], float(theirs[i, k]),
                                                 rel_tol=1e-9, abs_tol=1e-12), (i, k))


@unittest.skipIf(torch is None, "needs torch")
class ExportTest(unittest.TestCase):
    def test_export_carries_the_spread(self):
        model = TM.make("vdn", ACTING)
        w = TM.export(model, 3, [0.0] * N_IN, [1.0] * N_IN, 5.0, spread=7.5)
        self.assertEqual(TW.decode(TW.encode(w)).spread, 7.5)
        self.assertEqual(TM.export(model, 3, [0.0] * N_IN, [1.0] * N_IN, 5.0).spread, 1.0)

    @no_grad
    def test_export_computes_what_torch_computes(self):
        rng = random.Random(5)
        for arch in ("factored", "vdn"):
            model = TM.make(arch, ACTING)
            randomise(model, 4)
            mean = [rng.uniform(-1, 1) for _ in range(N_IN)]
            scale = [rng.uniform(0.5, 2) for _ in range(N_IN)]
            w = TW.decode(TW.encode(TM.export(model, 7, mean, scale, 5.0)))
            self.assertEqual((w.version, w.arch, w.acting), (7, TW.ARCHS[arch], ACTING))
            for _ in range(5):
                x = [rng.uniform(-12, 12) for _ in range(N_IN)]
                xs = TM.scale_inputs(torch.tensor([x], dtype=torch.float64),
                                     torch.tensor(mean, dtype=torch.float64),
                                     torch.tensor(scale, dtype=torch.float64), 5.0)
                ours = TW.forward(w, x)
                theirs = model.scores(xs)[0].detach()
                for i in range(ACTING):
                    for k in range(4):
                        self.assertTrue(math.isclose(ours[i][k], float(theirs[i, k]),
                                                     rel_tol=1e-9, abs_tol=1e-12),
                                        (arch, i, k))



@unittest.skipIf(torch is None, "needs torch")
class HeadsTest(unittest.TestCase):
    HEADS = 4

    def model(self, hold_ref=True, scale=1.5):
        torch.manual_seed(3)
        return TM.make("vdn", ACTING, hold_ref=hold_ref, heads=self.HEADS, prior_scale=scale)

    @no_grad
    def test_one_head_is_the_net_as_before(self):
        torch.manual_seed(3)
        a = TM.make("vdn", ACTING, hold_ref=True)
        torch.manual_seed(3)
        b = TM.make("vdn", ACTING, hold_ref=True, heads=1, prior_scale=0.0)
        self.assertIsNone(b.priors)
        for pa, pb in zip(a.state_dict().values(), b.state_dict().values()):
            self.assertTrue(torch.equal(pa, pb))
        randomise(b, 2)
        x = torch.randn(4, N_IN, dtype=torch.float64)
        whole = b.scores(x)
        for level in range(ACTING):
            self.assertTrue(torch.equal(b.level_scores(x, level)[:, 0, :], whole[:, level, :]))

    @no_grad
    def test_cold_heads_differ_by_their_priors_alone(self):
        model = self.model(hold_ref=False)
        x = torch.randn(6, N_IN, dtype=torch.float64)
        self.assertEqual(tuple(model.level_scores(x, 0).shape), (6, 1, 4))
        self.assertEqual(float(model.level_scores(x, 0).abs().max()), 0.0)   # L0: no prior
        for level in range(1, ACTING):
            got = model.level_scores(x, level)
            self.assertEqual(tuple(got.shape), (6, self.HEADS, 4))
            view = torch.cat([x, torch.zeros(6, 1, dtype=x.dtype)], 1)[:, getattr(model, f"idx{level}")]
            want = 1.5 * model.priors[level - 1](view)
            self.assertTrue(torch.allclose(got, want, rtol=0, atol=1e-15))
            for k in range(1, self.HEADS):
                self.assertFalse(torch.allclose(got[:, 0], got[:, k]), (level, k))
        with self.assertRaises(ValueError):
            model.scores(x)

    def test_priors_are_never_trained_and_the_target_holds_them(self):
        import copy
        model = self.model()
        names = {n for n, _ in model.named_parameters()}
        self.assertFalse(any(n.startswith("priors") for n in names))
        self.assertTrue(any(n.startswith("priors") for n in model.state_dict()))
        target = copy.deepcopy(model)
        before = [b.clone() for b in model.priors.buffers()]
        opt = torch.optim.Adam(model.parameters(), lr=0.1)
        x = torch.randn(8, N_IN, dtype=torch.float64)
        loss = model.level_scores(x, 2).pow(2).sum()
        opt.zero_grad()
        loss.backward()
        opt.step()
        for a, b, c in zip(before, model.priors.buffers(), target.priors.buffers()):
            self.assertTrue(torch.equal(a, b))
            self.assertTrue(torch.equal(a, c))
        # The output layer is the heads' (4 values each), and it moved.
        out = model.nets[2][-1]
        self.assertEqual(out.out_features, 4 * self.HEADS)
        self.assertGreater(float(out.weight.detach().abs().max()), 0.0)

    @no_grad
    def test_the_export_folds_each_prior_into_its_head(self):
        rng = random.Random(9)
        for hold_ref in (False, True):
            model = self.model(hold_ref=hold_ref)
            for trained in (False, True):
                if trained:
                    randomise(model, 6)
                mean = [rng.uniform(-1, 1) for _ in range(N_IN)]
                scale = [rng.uniform(0.5, 2) for _ in range(N_IN)]
                w = TW.decode(TW.encode(TM.export(model, 2, mean, scale, 5.0)))
                self.assertEqual((w.heads, len(w.nets)), (self.HEADS, 1 + (ACTING - 1) * self.HEADS))
                for _ in range(4):
                    x = [rng.uniform(-12, 12) for _ in range(N_IN)]
                    xs = TM.scale_inputs(torch.tensor([x], dtype=torch.float64),
                                         torch.tensor(mean, dtype=torch.float64),
                                         torch.tensor(scale, dtype=torch.float64), 5.0)
                    ours = TW.head_forward(w, x, hold_ref)
                    for level in range(ACTING):
                        theirs = model.level_scores(xs, level)[0]
                        self.assertEqual(len(ours[level]), theirs.shape[0])
                        for k, head in enumerate(ours[level]):
                            for a in range(4):
                                self.assertTrue(math.isclose(head[a], float(theirs[k, a]),
                                                             rel_tol=1e-9, abs_tol=1e-12),
                                                (hold_ref, trained, level, k, a))

    def test_the_refusals(self):
        with self.assertRaises(ValueError):
            TM.make("factored", ACTING, heads=2)
        with self.assertRaises(ValueError):
            TM.make("vdn", 1, heads=2)
        with self.assertRaises(ValueError):
            TM.make("vdn", ACTING, layers=0, heads=2)
        for bad in (0, 1.0, True):
            with self.assertRaises(ValueError, msg=bad):
                TM.make("vdn", ACTING, heads=bad)
        with self.assertRaises(ValueError):
            TM.fold_prior([([[1.0]], [0.0])], [([[1.0]], [0.0])], 1.0)


if __name__ == "__main__":
    unittest.main()
