"""The turn mode's weights file (learner/turn_weights.py, controller/turn.h
RLTW0001): the inputs and views match the plugin's, the file round-trips,
bad files are refused, and the golden files the plugin's
turn_plugin_test.cc reads (TurnGolden): fixed weights of both arms, a few
inputs (some past the clip, one not finite), and the scores this module's
forward pass gives, which follows turn.cc's order of operations; and the
same for a file with bootstrapped heads (turn_golden_heads.*, TurnGolden's
HeadScores test). Regenerate after an intended change with RL_REGEN_GOLDEN=1
and review the diff."""

import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from learner import turn_weights as TW  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "controller" / "tests" / "fixtures"
GOLDEN_TXT = FIXTURES / "turn_golden.txt"
HEADS_BIN = FIXTURES / "turn_golden_heads.bin"
HEADS_TXT = FIXTURES / "turn_golden_heads.txt"
RUNGS_BIN = FIXTURES / "turn_golden_rungs.bin"
RUNGS_TXT = FIXTURES / "turn_golden_rungs.txt"
ACTING = 5
L0_ONLY_BIN = FIXTURES / "turn_golden_l0_only.bin"
UNIFIED_BIN = FIXTURES / "turn_golden_unified.bin"
L0_RUNGS_TXT = FIXTURES / "turn_golden_l0_rungs.txt"
HEADS_ACTING, HEADS = 3, 3
RUNGS_ACTING, N_RUNGS = 4, 5
N_K_RUNGS = 5


def value(seed, i, j, k):
    return round(math.sin(seed * (7 * i + 3 * j + 11 * k + 1)) * 0.3, 6)


def fixed_net(view, outputs, seed, hidden=(7, 5)):
    layers, width = [], len(view)
    for li, h in enumerate(list(hidden) + [outputs]):
        rows = [[value(seed, li, r, c) for c in range(width)] for r in range(h)]
        layers.append((rows, [value(seed, li + 10, r, 0) for r in range(h)]))
        width = h
    return TW.Net(view, layers)


def golden(arch: str) -> TW.TurnWeights:
    n = len(TW.feature_names(ACTING))
    mean = [value(0.3, 20, i, 0) for i in range(n)]
    scale = [0.5 + abs(value(0.9, 21, i, 0)) for i in range(n)]
    if arch == "factored":
        nets = [fixed_net(list(range(n)), 1 + 4 * ACTING, 0.7)]
    else:
        nets = [fixed_net(TW.vdn_view(level, ACTING), 4, 0.5 + 0.1 * level)
                for level in range(ACTING)]
    return TW.TurnWeights(version=4, arch=TW.ARCHS[arch], acting=ACTING, clip=5.0,
                          mean=mean, scale=scale, nets=nets, spread=2.5)


def golden_heads() -> TW.TurnWeights:
    """A VDN file with heads: L0's net, then HEADS per deeper level, each its
    own fixed net."""
    n = len(TW.feature_names(HEADS_ACTING))
    nets = [fixed_net(TW.vdn_view(0, HEADS_ACTING), 4, 0.45)]
    for level in range(1, HEADS_ACTING):
        nets += [fixed_net(TW.vdn_view(level, HEADS_ACTING), 4, 0.5 + 0.1 * level + 0.03 * k)
                 for k in range(HEADS)]
    return TW.TurnWeights(version=6, arch=1, acting=HEADS_ACTING, clip=5.0,
                          mean=[value(0.3, 20, i, 0) for i in range(n)],
                          scale=[0.5 + abs(value(0.9, 21, i, 0)) for i in range(n)],
                          nets=nets, spread=1.5, heads=HEADS)


def heads_lines():
    n = len(TW.feature_names(HEADS_ACTING))
    lines = []
    for c in range(3):
        x = [value(1.1, 50 + c, i, 0) * (4 if c < 2 else 40) for i in range(n)]
        if c == 2:
            x[1] = math.nan
        every = TW.head_forward(golden_heads(), x, hold_ref=True)
        xs = " ".join("nan" if not math.isfinite(v) else repr(float(v)) for v in x)
        ss = " ".join(repr(float(s)) for level in every for head in level for s in head)
        lines.append(f"heads {HEADS_ACTING} {HEADS} 1 {n} {xs} | {ss}")
    return lines


def golden_rungs() -> TW.TurnWeights:
    """An RLTW0003 file: L0's VDN net plus (RUNGS_ACTING - 1) deep linear rung
    models over N_SLOW features."""
    n = len(TW.feature_names(RUNGS_ACTING))
    nets = [fixed_net(TW.vdn_view(0, RUNGS_ACTING), 4, 0.42)]
    deep = []
    for level in range(1, RUNGS_ACTING):
        dm_mean = [value(0.25 + 0.05 * level, 60, f, 0) for f in range(TW.N_SLOW)]
        dm_scale = [0.4 + abs(value(0.75 + 0.05 * level, 61, f, 0)) for f in range(TW.N_SLOW)]
        dm_bias = [value(0.35 + 0.1 * level, 62, r, 0) for r in range(N_RUNGS)]
        dm_w = [[value(0.55 + 0.1 * level, 63, r, f) for f in range(TW.N_SLOW)] for r in range(N_RUNGS)]
        deep.append(TW.DeepRungModel(dm_mean, dm_scale, dm_bias, dm_w))
    return TW.TurnWeights(version=7, arch=1, acting=RUNGS_ACTING, clip=5.0,
                          mean=[value(0.3, 20, i, 0) for i in range(n)],
                          scale=[0.5 + abs(value(0.9, 21, i, 0)) for i in range(n)],
                          nets=nets, spread=1.75, heads=1, deep_rungs=deep)


def golden_l0_bias(seed: float) -> list:
    return [value(seed, 90, r, 0) * 4 for r in range(N_K_RUNGS)]


def golden_l0_only() -> TW.TurnWeights:
    """An RLTW0004 file for L0 alone (acting 1): no nets, L0's biases."""
    n = len(TW.feature_names(1))
    return TW.TurnWeights(version=9, arch=1, acting=1, clip=5.0, mean=[0.0] * n,
                          scale=[1.0] * n, nets=[], spread=1.25, heads=1,
                          deep_rungs=None, l0_bias=golden_l0_bias(0.61))


def golden_unified() -> TW.TurnWeights:
    """An RLTW0004 file for L0 and L1..L3 (acting 4): no nets, L0's biases,
    then the deep models of golden_rungs()."""
    n = len(TW.feature_names(RUNGS_ACTING))
    return TW.TurnWeights(version=11, arch=1, acting=RUNGS_ACTING, clip=5.0, mean=[0.0] * n,
                          scale=[1.0] * n, nets=[], spread=2.5, heads=1,
                          deep_rungs=golden_rungs().deep_rungs, l0_bias=golden_l0_bias(0.83))


def l0_rungs_lines():
    """Per case: file, acting, K rungs, deep rungs ; the deep levels' slow
    inputs | L0's rung scores ; the deep levels' rung scores."""
    lines = []
    for name, w in (("l0_only", golden_l0_only()), ("unified", golden_unified())):
        n_m = len(w.deep_rungs[0].bias) if w.deep_rungs else 0
        for c in range(2):
            slow_x = [[0.0] * TW.N_SLOW]
            for lv in range(1, w.acting):
                row = [value(1.7, 85 + c, lv, f) * (3 if c == 0 else 50) for f in range(TW.N_SLOW)]
                if c == 1 and lv == 1:
                    row[2] = math.nan
                slow_x.append(row)
            rs = TW.rung_forward(w, slow_x)
            sxs = " ".join("nan" if not math.isfinite(v) else repr(float(v))
                           for row in slow_x[1:] for v in row)
            l0s = " ".join(repr(float(v)) for v in rs[0])
            deep = " ".join(repr(float(v)) for level in rs[1:] for v in level)
            lines.append(f"l0rungs {name} {w.acting} {len(w.l0_bias)} {n_m} ; {sxs} | {l0s} ; {deep}")
    return lines


def rungs_lines():
    n = len(TW.feature_names(RUNGS_ACTING))
    w = golden_rungs()
    lines = []
    for c in range(3):
        x = [value(1.2, 70 + c, i, 0) * (4 if c < 2 else 40) for i in range(n)]
        if c == 2:
            x[2] = math.nan
        slow_x = [[0.0] * TW.N_SLOW]
        for lv in range(1, RUNGS_ACTING):
            row = [value(1.4, 80 + c, lv, f) * (3 if c < 2 else 50) for f in range(TW.N_SLOW)]
            if c == 2 and lv == 2:
                row[1] = math.nan
            slow_x.append(row)
        l0 = TW.forward(w, x, hold_ref=True)[0]
        rs = TW.rung_forward(w, slow_x)
        xs = " ".join("nan" if not math.isfinite(v) else repr(float(v)) for v in x)
        sxs = " ".join("nan" if not math.isfinite(v) else repr(float(v))
                       for row in slow_x[1:] for v in row)
        l0s = " ".join(repr(float(v)) for v in l0)
        rss = " ".join(repr(float(v)) for row in rs[1:] for v in row)
        lines.append(f"rungs {RUNGS_ACTING} {N_RUNGS} 1 {n} {xs} ; {sxs} | {l0s} ; {rss}")
    return lines


def cases():
    n = len(TW.feature_names(ACTING))
    xs = [[value(1.3, 30 + c, i, 0) * 4 for i in range(n)] for c in range(2)]
    big = [value(1.7, 40, i, 0) * 40 for i in range(n)]    # past the clip
    big[3] = math.nan                                       # not finite: 0
    return xs + [big]


def golden_lines():
    lines = []
    for arch in ("factored", "vdn"):
        w = golden(arch)
        for x in cases():
            scores = TW.forward(w, x)
            xs = " ".join("nan" if not math.isfinite(v) else repr(float(v)) for v in x)
            ss = " ".join(repr(float(s)) for level in scores for s in level)
            lines.append(f"{arch} {len(x)} {xs} | {ss}")
    return lines


class InputsTest(unittest.TestCase):
    def test_names_blocks_and_views_match_the_plugin(self):
        names = TW.feature_names(ACTING)
        self.assertEqual(len(names), 35)
        self.assertEqual(names[:6], list(TW.GLOBAL))
        self.assertEqual(names[6:11], list(TW.L0_BLOCK))
        self.assertEqual(names[11], "l1_score")
        self.assertEqual(names[34], "l4_probes_get")
        self.assertEqual(TW.block(0, ACTING), list(range(6, 11)))
        self.assertEqual(TW.block(2, ACTING), list(range(17, 23)))
        self.assertIsNone(TW.block(5, ACTING))
        # 17 inputs at L0, 23 at L1, 24 deeper (the design's VDN section).
        self.assertEqual([len(TW.vdn_view(i, ACTING)) for i in range(ACTING)],
                         [17, 23, 24, 24, 24])
        self.assertEqual(TW.vdn_view(4, ACTING)[12:18], [-1] * 6)
        self.assertEqual(TW.vdn_view(1, ACTING)[6:11], list(range(6, 11)))


class FileTest(unittest.TestCase):
    def test_round_trip_and_refusals(self):
        for arch in ("factored", "vdn"):
            w = golden(arch)
            back = TW.decode(TW.encode(w))
            self.assertEqual((back.version, back.arch, back.acting), (4, w.arch, ACTING))
            self.assertEqual(back.mean, w.mean)
            self.assertEqual(back.spread, 2.5)    # the reward's spread rides along
            for x in cases():
                self.assertEqual(TW.forward(back, x), TW.forward(w, x))
            data = bytearray(TW.encode(w))
            data[40] ^= 1
            with self.assertRaises(ValueError):
                TW.decode(bytes(data))
        bad = golden("vdn")
        bad.nets = bad.nets[:4]
        with self.assertRaises(ValueError):
            TW.encode(bad)
        bad = golden("factored")
        bad.scale[0] = 0
        with self.assertRaises(ValueError):
            TW.encode(bad)
        for spread in (0.0, -1.0, math.nan, math.inf):
            bad = golden("vdn")
            bad.spread = spread
            with self.assertRaises(ValueError):
                TW.encode(bad)

    def test_write_atomic_replaces_the_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "w.bin")
            TW.write_atomic(golden("factored"), path)
            w = golden("factored")
            w.version = 5
            TW.write_atomic(w, path)
            self.assertEqual(TW.decode(Path(path).read_bytes()).version, 5)
            self.assertEqual(os.listdir(d), ["w.bin"])


class HeadsTest(unittest.TestCase):
    def test_the_layout_round_trips_and_counts_are_checked(self):
        w = golden_heads()
        self.assertEqual(len(w.nets), 1 + (HEADS_ACTING - 1) * HEADS)
        back = TW.decode(TW.encode(w))
        self.assertEqual(back.heads, HEADS)
        self.assertEqual(TW.encode(back), TW.encode(w))
        x = cases()[0][:w.n_in]
        every = TW.head_forward(back, x, hold_ref=True)
        self.assertEqual([len(level) for level in every], [1, HEADS, HEADS])
        # Head k of level i is the file's net 1 + (i - 1) heads + k.
        for level in (1, 2):
            for k in range(HEADS):
                one = TW.TurnWeights(w.version, 1, HEADS_ACTING, w.clip, w.mean, w.scale,
                                     [w.nets[0]] + [w.nets[TW.net_index(lv, k, HEADS)]
                                                    for lv in (1, 2)], w.spread)
                self.assertEqual(TW.forward(one, x, hold_ref=True)[level], every[level][k])
        # forward gives each level's head 0.
        self.assertEqual(TW.forward(w, x, True), [level[0] for level in every])
        for heads in (0, 2, True, 1.0):
            bad = golden_heads()
            bad.heads = heads
            with self.assertRaises(ValueError, msg=heads):
                TW.encode(bad)
        bad = golden_heads()
        bad.nets = bad.nets[:-1]
        with self.assertRaises(ValueError):
            TW.encode(bad)
        data = bytearray(TW.encode(golden("vdn")))
        self.assertEqual(TW.decode(bytes(data)).heads, 1)
        # A factored file has no heads.
        bad = golden("factored")
        bad.heads = 2
        with self.assertRaises(ValueError):
            TW.encode(bad)
        with self.assertRaises(ValueError):
            TW.head_forward(golden("factored"), x)

    def test_the_heads_golden_files_are_current(self):
        lines = heads_lines()
        if os.environ.get("RL_REGEN_GOLDEN") == "1":
            HEADS_BIN.write_bytes(TW.encode(golden_heads()))
            HEADS_TXT.write_text("\n".join(lines) + "\n")
        self.assertEqual(HEADS_BIN.read_bytes(), TW.encode(golden_heads()))
        self.assertEqual(HEADS_TXT.read_text().splitlines(), lines)


class GoldenTest(unittest.TestCase):
    def test_golden_files_are_current(self):
        lines = golden_lines()
        if os.environ.get("RL_REGEN_GOLDEN") == "1":
            for arch in ("factored", "vdn"):
                (FIXTURES / f"turn_golden_{arch}.bin").write_bytes(TW.encode(golden(arch)))
            GOLDEN_TXT.write_text("\n".join(lines) + "\n")
        for arch in ("factored", "vdn"):
            self.assertEqual((FIXTURES / f"turn_golden_{arch}.bin").read_bytes(),
                             TW.encode(golden(arch)), arch)
        self.assertEqual(GOLDEN_TXT.read_text().splitlines(), lines)


class RungsV3Test(unittest.TestCase):
    def test_rltw0003_round_trip_forward_pick_and_refusals(self):
        w = golden_rungs()
        raw = TW.encode(w)
        self.assertEqual(raw[:8], TW.MAGIC_V3)
        back = TW.decode(raw)
        self.assertEqual((back.version, back.arch, back.acting, back.heads, back.spread),
                         (7, 1, RUNGS_ACTING, 1, 1.75))
        self.assertIsNotNone(back.deep_rungs)
        self.assertEqual(len(back.deep_rungs), RUNGS_ACTING - 1)
        self.assertEqual(TW.encode(back), raw)
        # RLTW0002 stays byte-identical when deep_rungs is None
        v2 = TW.encode(golden("vdn"))
        self.assertEqual(v2[:8], TW.MAGIC)
        self.assertIsNone(TW.decode(v2).deep_rungs)
        # Forward pass and rung_forward
        x = cases()[0][:w.n_in]
        sx = [[0.0] * TW.N_SLOW] + [[0.5, 0.1, 1.0, 0.8, 0.6] for _ in range(1, RUNGS_ACTING)]
        l0 = TW.forward(back, x, hold_ref=True)
        self.assertEqual(len(l0), RUNGS_ACTING)
        self.assertEqual(l0[1:], [[0.0] * TW.N_ACTIONS for _ in range(1, RUNGS_ACTING)])
        rs = TW.rung_forward(back, sx)
        self.assertEqual(rs[0], [])
        self.assertEqual([len(r) for r in rs[1:]], [N_RUNGS] * (RUNGS_ACTING - 1))
        self.assertEqual(rs, TW.rung_forward(w, sx))
        # pick_target_rung: margin and tie-breaking
        scores = [0.1, 0.5, 0.4, 0.6, 0.6]
        mask = [True, True, True, True, True]
        self.assertEqual(TW.pick_target_rung(scores, mask, 2, 0.0), 3)      # tie 3 vs 4 -> lowest index 3
        self.assertEqual(TW.pick_target_rung(scores, mask, 2, 0.25), 2)     # 0.6 - 0.4 = 0.2 <= 0.25 -> hold
        self.assertEqual(TW.pick_target_rung(scores, mask, 2, 0.19), 3)     # 0.6 - 0.4 = 0.2 > 0.19 -> switch
        self.assertEqual(TW.pick_target_rung(scores, [True, True, True, False, True], 2, 0.0), 4)
        self.assertEqual(TW.pick_target_rung([0.0] * 5, mask, 2, 0.0), 2)   # all tie -> hold r_now
        # Checksum corruption & refusals
        corrupt = bytearray(raw)
        corrupt[-1] ^= 1
        with self.assertRaises(ValueError):
            TW.decode(bytes(corrupt))
        with self.assertRaises(ValueError):
            TW.rung_forward(golden("vdn"), sx)
        bad = golden_rungs()
        bad.deep_rungs[0].scale[0] = 0.0
        with self.assertRaises(ValueError):
            TW.encode(bad)
        bad2 = golden_rungs()
        bad2.nets = bad2.nets + bad2.nets
        with self.assertRaises(ValueError):
            TW.encode(bad2)
        bad3 = golden_rungs()
        bad3.heads = 2
        with self.assertRaises(ValueError):
            TW.encode(bad3)

    def test_rltw0004_round_trips_and_has_its_sizes(self):
        for w, size in ((golden_l0_only(), 296), (golden_unified(), 1556)):
            raw = TW.encode(w)
            self.assertEqual(raw[:8], TW.MAGIC_V4)
            self.assertEqual(len(raw), size)
            back = TW.decode(raw)
            self.assertEqual(back, w)
            self.assertEqual(back.nets, [])
            self.assertEqual(TW.encode(back), raw)
        self.assertIsNone(TW.decode(TW.encode(golden_l0_only())).deep_rungs)
        self.assertEqual(len(TW.decode(TW.encode(golden_unified())).deep_rungs), RUNGS_ACTING - 1)

    def test_rltw0004_scores_are_the_biases_then_the_deep_models(self):
        w = golden_unified()
        sx = [[0.0] * TW.N_SLOW] + [[0.5] * TW.N_SLOW for _ in range(1, RUNGS_ACTING)]
        rs = TW.rung_forward(w, sx)
        self.assertEqual(rs[0], w.l0_bias)
        v3 = golden_rungs()
        self.assertEqual(rs[1:], TW.rung_forward(v3, sx)[1:])
        self.assertEqual(TW.rung_forward(golden_l0_only(), []), [golden_l0_only().l0_bias])

    def test_rltw0004_bad_files_are_refused(self):
        def refused(mutate):
            w = golden_unified()
            mutate(w)
            with self.assertRaises(ValueError):
                TW.encode(w)
        refused(lambda w: setattr(w, "nets", golden_rungs().nets))      # a net in a no-net file
        refused(lambda w: setattr(w, "l0_bias", []))                     # no K rung
        refused(lambda w: setattr(w, "heads", 2))
        refused(lambda w: setattr(w, "arch", 0))
        refused(lambda w: setattr(w, "deep_rungs", w.deep_rungs[:1]))    # deep model count
        refused(lambda w: w.l0_bias.__setitem__(0, math.inf))
        l0 = golden_l0_only()
        l0.acting = 2
        l0.mean, l0.scale = [0.0] * len(TW.feature_names(2)), [1.0] * len(TW.feature_names(2))
        with self.assertRaises(ValueError):                              # L0 alone needs acting 1
            TW.encode(l0)
        raw = TW.encode(golden_l0_only())
        for bad in (raw[:-1], raw + b"\0", bytearray(raw)):
            if isinstance(bad, bytearray):
                bad[-1] ^= 1
            with self.assertRaises(ValueError):
                TW.decode(bytes(bad))
        # A file that claims a net: the checksum is right, the content is not.
        payload = bytearray(raw[32:])
        n_in = len(TW.feature_names(1))
        at = 4 + 4 + 4 + 8 + 8 + 8 + 16 * n_in
        payload[at:at + 4] = (1).to_bytes(4, "little")
        forged = raw[:16] + len(payload).to_bytes(8, "little") + \
            TW.fnv1a64(bytes(payload)).to_bytes(8, "little") + bytes(payload)
        with self.assertRaises(ValueError):
            TW.decode(forged)

    def test_the_l0_rungs_golden_files_are_current(self):
        lines = l0_rungs_lines()
        if os.environ.get("RL_REGEN_GOLDEN") == "1":
            L0_ONLY_BIN.write_bytes(TW.encode(golden_l0_only()))
            UNIFIED_BIN.write_bytes(TW.encode(golden_unified()))
            L0_RUNGS_TXT.write_text("\n".join(lines) + "\n")
        self.assertEqual(L0_ONLY_BIN.read_bytes(), TW.encode(golden_l0_only()))
        self.assertEqual(UNIFIED_BIN.read_bytes(), TW.encode(golden_unified()))
        self.assertEqual(L0_RUNGS_TXT.read_text().splitlines(), lines)

    def test_the_rungs_golden_files_are_current(self):
        lines = rungs_lines()
        if os.environ.get("RL_REGEN_GOLDEN") == "1":
            RUNGS_BIN.write_bytes(TW.encode(golden_rungs()))
            RUNGS_TXT.write_text("\n".join(lines) + "\n")
        self.assertEqual(RUNGS_BIN.read_bytes(), TW.encode(golden_rungs()))
        self.assertEqual(RUNGS_TXT.read_text().splitlines(), lines)


if __name__ == "__main__":
    unittest.main()
