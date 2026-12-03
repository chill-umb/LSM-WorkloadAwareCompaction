"""The turn mode's two value functions in torch (the design's §8 and §9;
controller/turn.h TurnScores runs the exported weights):

* factored, one agent: a shared body feeds V(s) and four advantages per
  acting level, Q(s, a) = V + sum_i (A_i(a_i) - mean of A_i over the allowed
  actions);
* vdn, one agent per acting level: each a small net on its own view
  (turn_weights.vdn_view), Q_tot(s, a) = sum_i Q_i(o_i, a_i). With hold_ref
  (the plugin's turn_hold_ref) an agent's output 0 is hold's value and each
  other output that move's difference from hold: Q_i(hold) = out_0,
  Q_i(a) = out_0 + out_a. A move no gradient step has reached then scores
  exactly hold's value (not 0), so the greedy tie and the target's best next
  move go to hold.

The output layers start at zero, so every action ties and the plugin holds
(cold start). Inputs reach the nets already scaled and clipped
(scale_inputs), as the plugin scales them.

Bootstrapped heads (VDN, heads above 1; docs/BOOTSTRAPPED_HEADS.md): every
level from 1 on has one shared body and `heads` output heads (one output
layer of 4 heads values, still starting at zero), and each head a fixed
random prior net of the body's shape that is never trained (PriorNets,
Osband et al. 2018): head k's outputs are its trained outputs plus
prior_scale times its prior's. L0 keeps one net. The export folds each head
and its prior into one plain net per head (the plugin needs no prior)."""

from __future__ import annotations

import torch

from . import turn_weights as TW

N_ACTIONS = TW.N_ACTIONS


def _mlp(n_in: int, hidden: int, layers: int, n_out: int) -> torch.nn.Sequential:
    mods, width = [], n_in
    for _ in range(layers):
        mods += [torch.nn.Linear(width, hidden), torch.nn.ReLU()]
        width = hidden
    out = torch.nn.Linear(width, n_out)
    torch.nn.init.zeros_(out.weight)
    torch.nn.init.zeros_(out.bias)
    mods.append(out)
    return torch.nn.Sequential(*mods).double()


def _linears(seq: torch.nn.Sequential) -> list:
    return [(m.weight.detach().double().tolist(), m.bias.detach().double().tolist())
            for m in seq if isinstance(m, torch.nn.Linear)]


class PriorNets(torch.nn.Module):
    """`heads` fixed random nets on one input view, never trained: each built
    as _mlp's layers with torch's default initialisation (its output layer
    too), kept as buffers so no optimiser, gradient clip or target update
    touches them and a deep copy (the target) holds the same priors."""

    def __init__(self, n_in: int, hidden: int, layers: int, heads: int,
                 n_out: int = N_ACTIONS):
        super().__init__()
        widths = [n_in] + [hidden] * layers + [n_out]
        self.n_layers = len(widths) - 1
        for li in range(self.n_layers):
            ws, bs = [], []
            for _ in range(heads):
                lin = torch.nn.Linear(widths[li], widths[li + 1]).double()
                ws.append(lin.weight.detach())
                bs.append(lin.bias.detach())
            self.register_buffer(f"w{li}", torch.stack(ws))      # [heads, out, in]
            self.register_buffer(f"b{li}", torch.stack(bs))      # [heads, out]

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """[B, in] -> [B, heads, n_out]."""
        h = torch.einsum("bi,hoi->bho", x, self.w0) + self.b0
        for li in range(1, self.n_layers):
            h = torch.einsum("bhi,hoi->bho", torch.relu(h), getattr(self, f"w{li}")) \
                + getattr(self, f"b{li}")
        return h

    def head_layers(self, k: int) -> list:
        """Head k's layers as _linears gives a trained net's."""
        return [(getattr(self, f"w{li}")[k].tolist(), getattr(self, f"b{li}")[k].tolist())
                for li in range(self.n_layers)]


def fold_prior(trained: list, prior: list, scale: float) -> list:
    """One plain net computing trained(x) + scale * prior(x) on the same
    view: the hidden layers side by side (the first stacked, each later one
    block-diagonal), the output rows joined with the prior's scaled. Both
    lists are [(rows, biases)] with the same layer count (at least two)."""
    if len(trained) != len(prior) or len(trained) < 2:
        raise ValueError("a prior folds into a net with hidden layers of its own shape")
    out = []
    last = len(trained) - 1
    for li, ((wt, bt), (wp, bp)) in enumerate(zip(trained, prior)):
        if li == 0:
            out.append(([list(r) for r in wt] + [list(r) for r in wp], list(bt) + list(bp)))
        elif li < last:
            nt, np_ = len(wt[0]), len(wp[0])
            out.append(([list(r) + [0.0] * np_ for r in wt] + [[0.0] * nt + list(r) for r in wp],
                        list(bt) + list(bp)))
        else:
            out.append(([list(a) + [scale * v for v in b] for a, b in zip(wt, wp)],
                        [a + scale * b for a, b in zip(bt, bp)]))
    return out


class FactoredNet(torch.nn.Module):
    arch = "factored"

    def __init__(self, acting: int, hidden: int = 64, layers: int = 2):
        super().__init__()
        self.acting = acting
        self.n_in = len(TW.feature_names(acting))
        self.net = _mlp(self.n_in, hidden, layers, 1 + N_ACTIONS * acting)

    def heads(self, xs: torch.Tensor):
        """V [B] and the advantages [B, acting, 4]."""
        o = self.net(xs)
        return o[:, 0], o[:, 1:].reshape(-1, self.acting, N_ACTIONS)

    def scores(self, xs: torch.Tensor) -> torch.Tensor:
        """What the plugin's greedy choice compares: the advantages."""
        return self.heads(xs)[1]

    def joint(self, xs: torch.Tensor, actions: torch.Tensor,
              masks: torch.Tensor) -> torch.Tensor:
        """Q(s, a) [B]; actions [B, acting] long, masks [B, acting, 4] bool."""
        v, a = self.heads(xs)
        allowed = masks.double()
        mean = (a * allowed).sum(-1) / allowed.sum(-1).clamp(min=1)
        taken = a.gather(-1, actions.unsqueeze(-1)).squeeze(-1)
        return v + (taken - mean).sum(-1)

    def export_nets(self) -> list:
        return [TW.Net(list(range(self.n_in)), _linears(self.net))]


class VdnNet(torch.nn.Module):
    arch = "vdn"

    def __init__(self, acting: int, hidden: int = 32, layers: int = 2,
                 hold_ref: bool = False, heads: int = 1, prior_scale: float = 0.0):
        super().__init__()
        if type(heads) is not int or heads < 1:
            raise ValueError(f"heads is a whole number >= 1, not {heads!r}")
        if heads > 1 and (acting < 2 or layers < 1):
            raise ValueError("heads above 1 need a level below L0 and hidden layers")
        self.acting = acting
        self.hold_ref = bool(hold_ref)
        self.heads = heads
        self.prior_scale = float(prior_scale)
        self.n_in = len(TW.feature_names(acting))
        self.views = [TW.vdn_view(level, acting) for level in range(acting)]
        # -1 (a zero pad) reads an appended column of zeros.
        for level, view in enumerate(self.views):
            self.register_buffer(
                f"idx{level}",
                torch.tensor([self.n_in if j < 0 else j for j in view], dtype=torch.long))
        self.nets = torch.nn.ModuleList(
            _mlp(len(view), hidden, layers, N_ACTIONS * self.heads_at(level))
            for level, view in enumerate(self.views))
        # Made after the nets, so one head leaves the nets' draws as before.
        self.priors = torch.nn.ModuleList(
            PriorNets(len(view), hidden, layers, heads)
            for view in self.views[1:]) if heads > 1 else None

    def heads_at(self, level: int) -> int:
        return 1 if level == 0 else self.heads

    def _hold_ref(self, out: torch.Tensor) -> torch.Tensor:
        if self.hold_ref:
            return torch.cat([out[..., :1], out[..., :1] + out[..., 1:]], -1)
        return out

    def level_scores(self, xs: torch.Tensor, level: int) -> torch.Tensor:
        """One level's values on each of its heads, [B, heads_at(level), 4]."""
        padded = torch.cat([xs, torch.zeros(xs.shape[0], 1, dtype=xs.dtype)], 1)
        view = padded[:, getattr(self, f"idx{level}")]
        out = self.nets[level](view).reshape(xs.shape[0], self.heads_at(level), N_ACTIONS)
        if self.heads_at(level) > 1:
            out = out + self.prior_scale * self.priors[level - 1](view)
        return self._hold_ref(out)

    def scores(self, xs: torch.Tensor) -> torch.Tensor:
        """Each agent's values from its own view, [B, acting, 4]. One head per
        level only: with heads, level_scores."""
        if self.heads > 1:
            raise ValueError("a net with heads has several values per level: level_scores")
        padded = torch.cat([xs, torch.zeros(xs.shape[0], 1, dtype=xs.dtype)], 1)
        out = torch.stack([net(padded[:, getattr(self, f"idx{level}")])
                           for level, net in enumerate(self.nets)], 1)
        return self._hold_ref(out)

    def joint(self, xs: torch.Tensor, actions: torch.Tensor,
              masks: torch.Tensor) -> torch.Tensor:
        """Q_tot(s, a) = sum_i Q_i(o_i, a_i) [B] (masks unused: no centring)."""
        del masks
        q = self.scores(xs)
        return q.gather(-1, actions.unsqueeze(-1)).squeeze(-1).sum(-1)

    def export_nets(self) -> list:
        """The file's nets (turn_weights.py): L0's, then each deeper level's
        heads in order, each head with its prior folded in."""
        if self.heads == 1:
            return [TW.Net(list(view), _linears(net))
                    for view, net in zip(self.views, self.nets)]
        out = [TW.Net(list(self.views[0]), _linears(self.nets[0]))]
        for level in range(1, self.acting):
            layers = _linears(self.nets[level])
            *hidden, (rows, biases) = layers
            prior = self.priors[level - 1]
            for k in range(self.heads):
                head = hidden + [(rows[N_ACTIONS * k:N_ACTIONS * (k + 1)],
                                  biases[N_ACTIONS * k:N_ACTIONS * (k + 1)])]
                out.append(TW.Net(list(self.views[level]),
                                  fold_prior(head, prior.head_layers(k), self.prior_scale)))
        return out


def make(arch: str, acting: int, hidden_factored: int = 64, hidden_vdn: int = 32,
         layers: int = 2, hold_ref: bool = False, heads: int = 1,
         prior_scale: float = 0.0) -> torch.nn.Module:
    if arch == "factored":
        if hold_ref:
            raise ValueError("hold_ref (turn_hold_ref) needs turn_arch vdn")
        if heads != 1:
            raise ValueError("heads (turn_heads) need turn_arch vdn")
        return FactoredNet(acting, hidden_factored, layers)
    if arch == "vdn":
        return VdnNet(acting, hidden_vdn, layers, hold_ref, heads, prior_scale)
    raise ValueError(f"turn_arch must be factored or vdn, not {arch!r}")


def scale_inputs(x: torch.Tensor, mean: torch.Tensor, scale: torch.Tensor,
                 clip: float) -> torch.Tensor:
    """As the plugin: (x - mean) / scale, a value that is not finite as 0,
    clipped to [-clip, clip]."""
    v = torch.where(torch.isfinite(x), (x - mean) / scale, torch.zeros_like(x))
    return v.clamp(-clip, clip)


def greedy(model: torch.nn.Module, xs: torch.Tensor,
           masks: torch.Tensor, prior: torch.Tensor | None = None) -> torch.Tensor:
    """Each level's best allowed action, ties to the lowest index (hold), as
    the plugin's Greedy: of the scores less the L0 prior when one is given
    (prior [B, acting, 4] in the reward's units, 0 but at L0). [B, acting]
    long."""
    s = model.scores(xs)
    if prior is not None:
        s = s - prior
    return s.masked_fill(~masks, float("-inf")).argmax(-1)


def prior_term(prior: torch.Tensor, actions: torch.Tensor, masks: torch.Tensor,
               arch: str) -> torch.Tensor:
    """What the L0 prior takes from Q(s, a) [B]. VDN: the taken actions'
    prior values summed; factored: each taken value less the mean over the
    allowed actions, as its advantages are centred."""
    taken = prior.gather(-1, actions.unsqueeze(-1)).squeeze(-1)
    if arch == "factored":
        allowed = masks.double()
        taken = taken - (prior * allowed).sum(-1) / allowed.sum(-1).clamp(min=1)
    return taken.sum(-1)


def joint_prior(model: torch.nn.Module, xs: torch.Tensor, actions: torch.Tensor,
                masks: torch.Tensor, prior: torch.Tensor | None = None) -> torch.Tensor:
    """Q(s, a) = the net's joint value less the L0 prior's term: the net
    learns the correction to the prior (controller/config.h turn_prior)."""
    q = model.joint(xs, actions, masks)
    return q if prior is None else q - prior_term(prior, actions, masks, model.arch)


def export(model: torch.nn.Module, version: int, mean: list, scale: list,
           clip: float, spread: float = 1.0,
           deep_rungs: list | None = None) -> TW.TurnWeights:
    if deep_rungs is not None:
        return TW.TurnWeights(version=version, arch=TW.ARCHS[model.arch],
                              acting=model.acting, clip=float(clip),
                              mean=[float(v) for v in mean],
                              scale=[float(v) for v in scale],
                              nets=[model.export_nets()[0]], spread=float(spread),
                              heads=1, deep_rungs=deep_rungs)
    return TW.TurnWeights(version=version, arch=TW.ARCHS[model.arch],
                          acting=model.acting, clip=float(clip),
                          mean=[float(v) for v in mean],
                          scale=[float(v) for v in scale],
                          nets=model.export_nets(), spread=float(spread),
                          heads=model.heads if model.arch == "vdn" else 1)
