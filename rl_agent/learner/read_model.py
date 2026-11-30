"""The read model: the stale copies a leveled tree holds, end to end, and the extra hidden scan steps a level's size
change will cause over the rest of the run (the read account "model", level_bill3_a4 "model"; level_bill3.py).

Derivation and offline check: ~/node_ops/diag/2026-11-25-readmodel (NOTES.md; heat.py, keyorder.py, loadlayout.py,
rangesim2.py, replay2.py, fctest2.py). Pure numpy; no trainer, torch or file dependency beyond the bundle it is given.

The tree as bands of write age. The key space is cut into cells (stretches of keys; each of the workload's key ranges
into a few, in key order). Coordinate g: run puts g >= 0 (g = puts so far when a copy was written); the loaded tree's
copies sit in g in [-1, 0) (filluniquerandom wrote every key once, in random order: a stretch phi of that axis holds a
share phi of every cell's keys). Per cell, every level is one band of g:
    memtable  [tm, now]                 every cell
    L0 file   [g_lo, g_hi]              every cell (a flush covers the whole key space)
    L1        [E1[c], y1]               y1 = the young edge of what L0 has merged into L1 (every cell)
    Li        [Ei[c], E(i-1)[c]]        i >= 2; below the deepest level a cell holds, Ei[c] = -1
A band keeps one copy of every key of its cell written in it at least once, so for a key written at rate lam per put
    P(copy in band) = 1 - (1 - phi) exp(-lam w),   w = run puts in the band, phi = loaded share in it,
and the band holds U = sum over the cell's key classes n_k (1 - (1 - phi) exp(-lam_k w)) keys. A key's copies beyond
its newest are stale; a scan passing the key steps over each (a hidden step). Hidden steps per turn:
    H = sum over cells and classes of n S (copies - 1),   S = scans x mean scan length x pi_r / N (per key of range r).
A merge out of Li (i >= 1) moves whole cells (RocksDB moves files: a key stretch with copies of every age) to L(i+1),
the cell of least overlap ratio U_(i+1),c / U_i,c first (kMinOverlappingRatio), ties to the smaller key; an L0 merge
moves every L0 file into L1. Driven by the run's real flushes and merges (sync), the model follows the real tree; for a
forecast it runs RocksDB's loop itself: after each flush, one job at a time on the level of the highest score (L0:
files / K; Li: bytes / target), one file's worth (`quantum` bytes) per job.

The bundle (JSON, made offline per workload and tree): "heat" {N, pi (per key range, by heat rank), hist (keys per
range by draw multiplicity), mean_scan_len, put_ratio}, "keypos" (key position of each heat rank), "cpr" (cells per
range, by heat rank), "layout" (the loaded tree's bytes per level and cell, [13][cells], from its MANIFEST), "rec"
(bytes per record)."""

from __future__ import annotations

import json

import numpy as np

NL = 13
MIN_CELL_BYTES = 4096.0


def split(lo, hi):
    """Run puts and loaded share of bands [lo, hi] (arrays)."""
    w = np.maximum(0.0, hi) - np.maximum(0.0, lo)
    phi = np.minimum(0.0, hi) - np.minimum(0.0, lo)
    return np.maximum(w, 0.0), np.maximum(phi, 0.0)


class Tree:
    """The band state of one tree (see the module text)."""

    def __init__(self, bundle: dict):
        h = bundle["heat"]
        pi = np.asarray(h["pi"], dtype=np.float64)
        hist = np.asarray(h["hist"], dtype=np.float64)
        cls = np.nonzero(hist)[0]
        R = len(pi)
        cpr = [int(v) for v in bundle["cpr"]]
        keypos = [int(v) for v in bundle["keypos"]]
        if len(cpr) != R or sorted(keypos) != list(range(R)):
            raise ValueError("the bundle's cpr / keypos do not match its key ranges")
        by_key = sorted(range(R), key=lambda r: keypos[r])
        self.rng = np.array([r for r in by_key for _ in range(cpr[r])])      # heat rank of each cell, key order
        self.ncell = len(self.rng)
        self.lam = (pi[:, None] * cls[None, :] / float(h["N"]))[self.rng]     # [cells, classes]
        self.n = hist[cls][None, :] / np.asarray(cpr, dtype=np.float64)[self.rng][:, None]
        self.S1 = float(h["mean_scan_len"]) * pi[self.rng] / float(h["N"])   # scan steps per key per scan
        self.put_ratio = float(h["put_ratio"])
        self.rec = float(bundle.get("rec", 1041.0))
        lay = np.asarray(bundle["layout"], dtype=np.float64)
        if lay.shape != (NL, self.ncell):
            raise ValueError(f"the bundle's layout is {lay.shape}, the model has {(NL, self.ncell)}")
        lay = lay.copy()
        lay[1] += lay[0]          # the loaded tree's L0 bytes count as L1's
        lay[0] = 0.0
        frac = lay / np.maximum(lay.sum(axis=0), 1.0)
        cum = np.cumsum(frac, axis=0)
        self.E = np.zeros((NL, self.ncell))
        for i in range(1, NL):
            self.E[i] = np.maximum(-1.0, -cum[i])
        self.now = 0.0
        self.tm = 0.0
        self.y1 = 0.0
        self.l0 = []                                # L0 files, newest first: (g_lo, g_hi)
        self.carry = np.zeros(NL)
        self.keys = np.zeros((NL, self.ncell))      # keys per level and cell (levels >= 1)
        for i in range(1, NL):
            self.keys[i] = self.U(self.E[i], self.top(i))

    # ------------------------------------------------------------- bands
    def top(self, i: int) -> np.ndarray:
        return np.full(self.ncell, self.y1) if i == 1 else self.E[i - 1]

    def U(self, lo, hi) -> np.ndarray:
        w, phi = split(lo, hi)
        return np.sum(self.n * (1.0 - (1.0 - phi[:, None]) * np.exp(-self.lam * w[:, None])), axis=1)

    def U_cell(self, c: int, lo: float, hi: float) -> float:
        w, phi = split(np.array([lo]), np.array([hi]))
        return float(np.sum(self.n[c] * (1.0 - (1.0 - phi[0]) * np.exp(-self.lam[c] * w[0]))))

    def level_bytes(self, i: int) -> float:
        return self.rec * float(self.keys[i].sum())

    def sizes(self) -> list:
        B = [0.0] * NL
        for lo, hi in self.l0:
            B[0] += self.rec * float(self.U(np.full(self.ncell, lo), np.full(self.ncell, hi)).sum())
        for i in range(1, NL):
            B[i] = self.level_bytes(i)
        return B

    # ------------------------------------------------------------- events
    def advance(self, puts_now: float) -> None:
        self.now = max(self.now, float(puts_now))

    def flush(self, puts_now: float) -> None:
        self.advance(puts_now)
        if self.now > self.tm:
            self.l0.insert(0, (self.tm, self.now))
            self.tm = self.now

    def l0_merge(self, nfiles: int) -> None:
        """The oldest nfiles L0 files merge into L1."""
        nfiles = min(int(nfiles), len(self.l0))
        if nfiles <= 0:
            return
        merged = self.l0[len(self.l0) - nfiles:]
        self.l0 = self.l0[:len(self.l0) - nfiles]
        self.y1 = max(self.y1, max(hi for _lo, hi in merged))
        self.keys[1] = self.U(self.E[1], self.top(1))

    def push(self, i: int, nbytes: float) -> None:
        """Move about nbytes of Li to L(i+1), whole cells, least overlap ratio first (overshoot carried)."""
        if not 1 <= i < NL - 1:
            return
        left = float(nbytes) + self.carry[i]
        while left > 0:
            ui = self.keys[i]
            ok = ui * self.rec > MIN_CELL_BYTES
            if not ok.any():
                left = 0.0
                break
            ratio = np.where(ok, self.keys[i + 1] / np.maximum(ui, 1e-9), np.inf)
            c = int(np.argmin(ratio))           # ties: the first cell, the smaller key
            left -= self.rec * ui[c]
            self.E[i, c] = (self.y1 if i == 1 else self.E[i - 1, c])
            self.keys[i, c] = 0.0
            self.keys[i + 1, c] = self.U_cell(c, self.E[i + 1, c], self.E[i, c])
        self.carry[i] = left

    # ------------------------------------------------------------- reads
    def hidden(self, scans: float) -> float:
        """Hidden steps per turn for `scans` scans per turn."""
        bands = [(np.full(self.ncell, self.tm), np.full(self.ncell, self.now))]
        bands += [(np.full(self.ncell, lo), np.full(self.ncell, hi)) for lo, hi in self.l0]
        bands += [(self.E[i], self.top(i)) for i in range(1, NL)]
        copies = np.zeros_like(self.lam)
        for lo, hi in bands:
            w, phi = split(lo, hi)
            if not (w > 0).any() and not (phi > 0).any():
                continue
            copies += 1.0 - (1.0 - phi[:, None]) * np.exp(-self.lam * w[:, None])
        S = scans * self.S1
        return float(np.sum(self.n * S[:, None] * (copies - 1.0)))

    def copy(self) -> "Tree":
        t = Tree.__new__(Tree)
        t.__dict__.update(self.__dict__)
        t.E = self.E.copy()
        t.keys = self.keys.copy()
        t.carry = self.carry.copy()
        t.l0 = list(self.l0)
        return t


def sim_turn(tr: Tree, targets: list, K: int, puts: float, flush_puts: float, quantum: float,
             max_jobs: int = 100000) -> None:
    """One turn of `puts` run puts under RocksDB's loop (see the module text). targets: bytes per level (index =
    level; 0 or missing = none)."""
    end = tr.now + puts
    K = max(1, int(K))
    jobs = 0
    while tr.tm + flush_puts <= end:
        tr.flush(tr.tm + flush_puts)
        while jobs < max_jobs:
            best, lv = 1.0, None
            s0 = len(tr.l0) / K
            if s0 >= best:
                best, lv = s0, 0
            for i in range(1, NL - 1):
                c = targets[i] if i < len(targets) else 0.0
                if not c or c <= 0:
                    continue
                sc = tr.level_bytes(i) / c
                if sc > best:
                    best, lv = sc, i
            if lv is None:
                break
            jobs += 1
            if lv == 0:
                tr.l0_merge(len(tr.l0))
            else:
                tr.push(lv, quantum)
    tr.advance(end)


def forecast(tr: Tree, targets: list, K: int, turns: int, puts: float, flush_puts: float, quantum: float,
             scans: float, every: int = 4) -> np.ndarray:
    """Hidden steps of each of the next `turns` turns from tr's state (tr is not changed); computed every `every`
    turns and held in between."""
    t = tr.copy()
    out = np.zeros(max(0, int(turns)))
    last = t.hidden(scans)
    for k in range(len(out)):
        sim_turn(t, targets, K, puts, flush_puts, quantum)
        if k % every == every - 1 or k == len(out) - 1:
            last = t.hidden(scans)
        out[k] = last
    return out


class ReadModel:
    """The read model of one run: follows the real tree turn by turn (sync) and forecasts a level's size change."""

    def __init__(self, bundle: dict, run_turns: int, every: int = 4):
        self.tree = Tree(bundle)
        self.run_turns = int(run_turns)
        self.every = int(every)
        self.t = -1
        self.puts = []            # run puts per turn
        self.flush_puts = []      # run puts between flushes
        self.scans = []           # scans per turn
        self.job_s = []           # bytes per merge out of a level >= 1
        self.last_flush = 0.0
        self.hold_cache = None    # (turn, key, curve)

    @classmethod
    def load(cls, path: str, run_turns: int, every: int = 4) -> "ReadModel":
        with open(path) as f:
            return cls(json.load(f), run_turns, every)

    def _mean(self, xs: list, default: float, n: int = 64) -> float:
        xs = xs[-n:]
        return float(sum(xs) / len(xs)) if xs else default

    def turn(self, t: int, events: list, op1: int, scans: float) -> None:
        """Turn t's real events in order: ("flush", op), ("l0", op, files), ("push", op, level, bytes)."""
        pr = self.tree.put_ratio
        before = self.tree.now
        for ev in events:
            kind, op = ev[0], float(ev[1])
            if kind == "flush":
                self.tree.flush(op * pr)
                if self.tree.now - self.last_flush > 0:
                    self.flush_puts.append(self.tree.now - self.last_flush)
                self.last_flush = self.tree.now
            elif kind == "l0":
                self.tree.advance(op * pr)
                self.tree.l0_merge(int(ev[2]))
            elif kind == "push":
                self.tree.advance(op * pr)
                self.tree.push(int(ev[2]), float(ev[3]))
                self.job_s.append(float(ev[3]))
        self.tree.advance(float(op1) * pr)
        self.puts.append(self.tree.now - before)
        self.scans.append(float(scans))
        self.t = int(t)

    def horizon(self) -> int:
        return max(0, self.run_turns - 1 - self.t)

    def curve(self, targets: list, K: int) -> np.ndarray:
        """Hidden steps per future turn (turns t+1 .. the run's last) under `targets` held from now."""
        scans = self._mean(self.scans, 0.0, 16)
        n = self.horizon()
        if scans <= 0 or n <= 0:
            return np.zeros(n)
        puts = self._mean(self.puts, 0.0)
        fp = self._mean(self.flush_puts, puts * 1.5)
        q = self._mean(self.job_s, 6.0e6, 256)
        if puts <= 0 or fp <= 0:
            return np.zeros(n)
        return forecast(self.tree, targets, K, n, puts, fp, q, scans, self.every)

    def move(self, targets: list, j: int, c_from: float, c_to: float, K: int) -> np.ndarray:
        """Extra hidden steps per future turn of level j's target c_from -> c_to, the other targets as given."""
        hold = list(targets)
        hold[j] = float(c_from)
        key = (self.t, tuple(round(float(v)) for v in hold), int(K))
        if self.hold_cache is not None and self.hold_cache[0] == key:
            h0 = self.hold_cache[1]
        else:
            h0 = self.curve(hold, K)
            self.hold_cache = (key, h0)
        moved = list(hold)
        moved[j] = float(c_to)
        return self.curve(moved, K) - h0
