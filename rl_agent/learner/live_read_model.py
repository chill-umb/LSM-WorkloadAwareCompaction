"""The live read model's inputs, read from the host log alone (schema 4, 2026-11-29).

Design: ~/node_ops/diag/2026-11-25-liveheat/LIVE_INPUTS_DESIGN.md. Rule: a live run uses
only what the run itself measures, plus the machine's calibration; nothing from the workload code, earlier runs or a
fixed bundle. This module is the first layer: what the run has logged so far, in the form the offline replay
(diag realtree.real_rows) reads from the MANIFEST and the RocksDB LOG.

LiveInputs.add(record) takes the host log's records in file order (as the trainer's LogTail reads them) and keeps:
- the seed tree: every live file at the first stamp that carries a "tree" (the settle stamp);
- the edits after it, in order: a flush adds L0 files; a merge removes its inputs and adds its outputs; a trivial
  move removes a file and adds it one level down. Each edit carries its operation count. A job whose inputs are all
  gone and whose outputs are all present raced the seed stamp (the stamp saw its install before its job_end was
  written) and is skipped;
- the current tree (the seed with every edit applied);
- the sampled scans (stride, samples, dropped).
Keys are db_bench's: a key's first 8 bytes, big-endian, are its key id (RLScanSampler::KeyPosition), so the host
log's key positions are the key ids the offline tools decode from the MANIFEST.

The second layer is the write-heat fit (diag realtree.real_rows + fit_sparse, "fix 1", as the 11-29 diagnosis ran it:
LH_FILES=realfine, LH_MU=0): replay() follows each fine key stretch's band (the window of write ages) at every level
through the edits and scores every file the run wrote against the bands it covers; fit() finds, per coarse stretch,
the mix of write rates (GRID) that explains the files' record counts. One change from the diag code, which the design
asked for: a row's fine-stretch terms are summed into its coarse stretches when the row is made. The fit's unknowns
are per coarse stretch, so the model is the same, and a flush file across the whole key range costs 256 terms, not
65,536. Replay takes the edits step by step, so a live run replays each edit once.

The third layer is the forecast (diag liveheat.TreeLive with RocksDB's file pick, LH_PICK=file, and rangesim2.sim_turn2,
the 11-29 "step 1 file pick" version): LiveTree holds the replayed bands with the fitted heat, sim_turn runs RocksDB's
leveled loop on it, forecast gives the hidden steps of each future turn; the scan heat (passes per key per scan, per
stretch) comes from the sampled scans. LiveReadModel puts the layers together for the trainer (level_bill3_a4 "model"
with read_model_live 1), in read_model.ReadModel's place. Checked against the diag code on the kept smoke run (diag
liveforecast_check.py, 2026-11-30): forecasts equal to 4e-16 per turn; hidden steps per scan nowcast through the run
within ~10% of the sampled scans' and RocksDB's skip counts once the fit has ~60 rows (diag livenowcast.py).
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import NamedTuple

import numpy as np

SCHEMA = 4
# Write rates per put per key (diag liveheat.GRID): a stretch's share of keys not rewritten in w puts is
# sum_j a_j exp(-GRID_j w).
GRID = np.concatenate([[0.0], np.logspace(-8, -2, 13)])
N_COARSE = 256        # the fit's unknowns: one rate mix per coarse stretch
N_FINE = 65536        # the stretches bands are followed on (4096 was too coarse: diag dupcheck, 2026-11-29)


class FileFacts(NamedTuple):
    """One file as the host log writes it: [level, number, bytes, records, s0, s1, k0, k1]. records is -1 when
    RocksDB had no table properties and 0 in a stamp's tree for a file whose stats it has not loaded."""
    level: int
    number: int
    bytes: int
    records: int
    s0: int
    s1: int
    k0: int
    k1: int


@dataclass
class Edit:
    """One change to the tree, as RocksDB installed it: kind is "flush", "merge" or "move" (a trivial move)."""
    op: int
    kind: str
    job: int
    add: list[FileFacts]
    remove: list[tuple[int, int]]          # (level, number)
    src: int = 0
    dst: int = 0
    rin: int = 0
    rout: int = 0


def _ok(record: dict) -> bool:
    return record.get("ok") in (True, 1, "1", "true")


def cell_overlap(ka: float, kb: float, edges: np.ndarray) -> np.ndarray:
    """Share of each cell's key span that [ka, kb] covers (both ends included)."""
    lo, hi = edges[:-1], edges[1:]
    return np.clip(np.minimum(hi, kb + 1.0) - np.maximum(lo, ka), 0.0, None) / (hi - lo)


def span_cover(samples, edges: np.ndarray) -> np.ndarray:
    """sum over samples (start, end, ...) of cell_overlap(start, max(start, end), edges), in one pass: each span
    [start, max(start, end) + 1) clipped to the edges adds 1 to the cells it spans whole and its share to the two
    end cells."""
    n = len(edges) - 1
    if not len(samples):
        return np.zeros(n)
    s = np.asarray([(r[0], r[1]) for r in samples], dtype=np.float64)
    a = np.clip(s[:, 0], edges[0], edges[-1])
    b = np.clip(np.maximum(s[:, 0], s[:, 1]) + 1.0, edges[0], edges[-1])
    width = np.diff(edges)
    ca = np.minimum(np.searchsorted(edges, a, side="right") - 1, n - 1)
    cb = np.minimum(np.searchsorted(edges, b, side="right") - 1, n)
    d = np.zeros(n + 1)
    np.add.at(d, ca, 1.0)
    np.add.at(d, cb, -1.0)
    cover = np.cumsum(d)[:n]
    np.add.at(cover, ca, -(a - edges[ca]) / width[ca])
    inner = cb < n
    np.add.at(cover, cb[inner], (b[inner] - edges[cb[inner]]) / width[cb[inner]])
    return cover


@dataclass
class LiveInputs:
    schema: int | None = None
    scan_stride: int = 0
    num_levels: int = 0
    seed_op: int | None = None
    seed: list[FileFacts] = field(default_factory=list)
    tree: dict[int, FileFacts] | None = None   # file number -> facts
    edits: list[Edit] = field(default_factory=list)
    samples: list[tuple[int, int, int, int]] = field(default_factory=list)   # (start, end, returned, hidden)
    dropped: int = 0
    raced: int = 0
    created: set = field(default_factory=set)   # every file a flush or merge of this run wrote
    faults: Counter = field(default_factory=Counter)

    @property
    def usable(self) -> bool:
        return self.schema is not None and self.schema >= SCHEMA and self.tree is not None

    def add(self, r: dict) -> None:
        kind = r.get("type")
        if kind == "header":
            self.schema = r.get("schema")
            self.scan_stride = int(r.get("scan_stride", 0))
            self.num_levels = int(r.get("num_levels", 0))
            return
        if kind == "scans":
            self.samples.extend(tuple(s) for s in r["s"])
            self.dropped += int(r.get("dropped", 0))
            return
        if kind == "flush_end" or kind == "job_end" and _ok(r) and r.get("trivial") not in (True, 1, "1", "true"):
            self.created.update(int(row[1]) for row in r.get("out", []))
        if self.tree is None:
            if kind == "stamp" and "tree" in r:
                self.seed_op = int(r["op"])
                self.seed = [FileFacts(*row) for row in r["tree"]]
                self.tree = {f.number: f for f in self.seed}
            return                                  # before the seed: the seed stamp already holds it
        if kind == "flush_end":
            add = [FileFacts(*row) for row in r.get("out", [])]
            for f in add:
                self.tree[f.number] = f
            if add:
                self.edits.append(Edit(int(r["op"]), "flush", int(r["job"]), add, []))
        elif kind == "job_end" and _ok(r):
            self._job(r)

    def _job(self, r: dict) -> None:
        remove = [(int(lv), int(n)) for lv, n in r["in"]]
        add = [FileFacts(*row) for row in r["out"]]
        present = [n in self.tree for _, n in remove]
        if not all(present):
            if not any(present) and all(f.number in self.tree for f in add):
                self.raced += 1
                return
            self.faults["merge input not in the tree"] += 1
        for _, n in remove:
            self.tree.pop(n, None)
        for f in add:
            self.tree[f.number] = f
        trivial = r.get("trivial") in (True, 1, "1", "true")
        self.edits.append(Edit(int(r["op"]), "move" if trivial else "merge", int(r["job"]), add, remove,
                               int(r["start_level"]), int(r["output_level"]),
                               int(r.get("rin", 0)), int(r.get("rout", 0))))

    # ------------------------------------------------------------------ derived inputs
    def written(self) -> list[FileFacts]:
        """The files the run wrote since the seed (flush and merge outputs; trivial moves write none)."""
        return [f for e in self.edits if e.kind != "move" for f in e.add]

    def load_seq(self) -> int:
        """The load's last sequence number: the first run-written L0 file's smallest one, less one (the offline
        rule); before any flush, the seed tree's largest."""
        firsts = [f.s0 for e in self.edits if e.kind == "flush" for f in e.add]
        if firsts:
            return min(firsts) - 1
        return max((f.s1 for f in self.seed), default=0)

    def record_bytes(self) -> float | None:
        """Bytes per record: of the files the run wrote, else of the seed tree's files with known records."""
        for files in (self.written(), self.seed):
            known = [f for f in files if f.records > 0]
            if known:
                return sum(f.bytes for f in known) / sum(f.records for f in known)
        return None

    def layout(self, n_cells: int) -> dict:
        """The seed tree on n_cells equal cuts of its key-id span: edges, bytes per level and cell (Bc, one row per
        level of the header's num_levels), and keys
        per cell (each file's records, or bytes / bytes per record where RocksDB had not loaded them, spread
        over the cells its key range covers)."""
        lo = min(f.k0 for f in self.seed)
        hi = max(f.k1 for f in self.seed) + 1
        edges = np.linspace(lo, hi, n_cells + 1)
        Bc = np.zeros((self.num_levels, n_cells))
        nkeys = np.zeros(n_cells)
        rec = self.record_bytes()
        for f in self.seed:
            ov = cell_overlap(f.k0, f.k1, edges)
            if ov.sum() <= 0:
                continue
            share = ov / ov.sum()
            Bc[f.level] += f.bytes * share
            nkeys += (f.records if f.records > 0 else f.bytes / rec) * share
        return {"edges": edges, "Bc": Bc, "nkeys": nkeys, "rec": rec}

    def scan_cover(self, edges: np.ndarray) -> np.ndarray:
        """Estimated scans that covered each cell so far: each sample's share of each cell between its first and
        last key, times the stride (one in stride seeks is sampled)."""
        return span_cover(self.samples, edges) * self.scan_stride

    def scan_heat(self, edges: np.ndarray) -> np.ndarray:
        """Passes per key per scan, per cell: the sampled scans' mean share of each cell's key span (a scan passes
        every key from its first to its last; keys spread evenly over a cell). Zero before any sample."""
        if not self.samples:
            return np.zeros(len(edges) - 1)
        return span_cover(self.samples, edges) / len(self.samples)

    # ------------------------------------------------------------------ the offline replay's view
    def manifest_view(self):
        """The edits as diag realtree.real_rows reads them: (edits, lf). edits = [(cf, add, dele)] with add tuples
        (level, number, bytes, k0, k1, s0, s1) and dele (level, number); lf = {number: (op, records, bytes, s0, s1,
        job)} for every file the run wrote. The time column is the operation count itself (w2o = identity)."""
        out = [(0, [(f.level, f.number, f.bytes, f.k0, f.k1, f.s0, f.s1) for f in self.seed], [])]
        lf = {}
        for e in self.edits:
            out.append((0, [(f.level, f.number, f.bytes, f.k0, f.k1, f.s0, f.s1) for f in e.add], list(e.remove)))
            if e.kind != "move":
                for f in e.add:
                    lf[f.number] = (e.op, f.records, f.bytes, f.s0, f.s1, e.job)
        return out, lf


def window(s0: int, s1: int, load_seq: int) -> tuple[float, float]:
    """Run puts and the load's share of the sequence-number window [s0, s1]."""
    w = max(0.0, s1 - max(s0, load_seq))
    phi = min(1.0, max(0.0, load_seq - s0 + 1) / load_seq) if s0 <= load_seq else 0.0
    return w, phi


def split(lo: np.ndarray, hi: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Run puts and loaded share of the band [lo, hi] in g coordinates (run puts; the load in [-1, 0))."""
    w = np.maximum(0.0, hi) - np.maximum(0.0, lo)
    phi = np.minimum(0.0, hi) - np.minimum(0.0, lo)
    return np.maximum(w, 0.0), np.maximum(phi, 0.0)


def project_simplex(V: np.ndarray) -> np.ndarray:
    """Each row of V onto the probability simplex."""
    n = V.shape[1]
    U = -np.sort(-V, axis=1)
    css = np.cumsum(U, axis=1) - 1.0
    cond = U - css / np.arange(1, n + 1) > 0
    rho = n - 1 - np.argmax(cond[:, ::-1], axis=1)
    theta = css[np.arange(V.shape[0]), rho] / (rho + 1.0)
    return np.maximum(V - theta[:, None], 0.0)


def _row(cells, share, C, y, weight, coarse):
    """A fit row with its fine-stretch terms summed into coarse stretches: (coarse ids, C summed [Q, J], y, weight)."""
    ids, inv = np.unique(coarse[cells], return_inverse=True)
    agg = np.zeros((len(ids), len(GRID)))
    np.add.at(agg, inv, share[:, None] * C)
    return ids, agg, y, weight


class Replay:
    """diag realtree.real_rows on the live edits, one edit at a time: the band state per level and fine stretch, and
    the fit rows. advance() takes the edits logged since its last call, so a live run replays each edit once.
    Bands start from the seed tree's layout; a flush adds L0 files with exact windows; an L0 merge moves L1's young
    edge to the newest merged L0 write; a merge or trivial move out of Li >= 1 moves the band down in the stretches
    its start-level files cover (>= half a stretch). Every file the run wrote is a row: records = sum over its
    stretches of keys x (1 - (1 - phi) M(w)), against the bands right after its edit; a run-created file that a
    trivial move carries down is scored again at its new level (diag behaviour). As in the diag code, edits before
    the first one that adds a run-written file (s1 > the load's last sequence number) move no band.
    The load's last sequence number and the layout are taken when the replay is made: make it once the run has
    flushed (load_seq is then fixed). The layout uses bytes per record only for seed files whose records RocksDB had
    not loaded, so it matches a replay made later as long as every seed file has its records."""

    def __init__(self, x: LiveInputs, n_fine: int = N_FINE, n_coarse: int = N_COARSE, want_rows: bool = True):
        self.x = x
        self.want_rows = want_rows
        self.load_seq = x.load_seq()
        lay = x.layout(n_fine)
        self.edges, self.nkeys = lay["edges"], lay["nkeys"]
        self.levels, self.NC = x.num_levels, n_fine
        self.coarse = np.minimum((np.arange(n_fine) * n_coarse) // n_fine, n_coarse - 1)
        B = lay["Bc"].copy()
        B[1] += B[0]
        B[0] = 0.0
        cum = np.cumsum(B / np.maximum(B.sum(axis=0), 1.0), axis=0)
        self.E = np.zeros((self.levels, n_fine))
        for i in range(1, self.levels):
            self.E[i] = np.maximum(-1.0, -cum[i])
        self.y1 = 0.0
        self.l0: dict[int, tuple[float, float]] = {}
        self.meta = {f.number: f for f in x.seed}
        self.rows = []
        self.started = False
        self.done = 0                       # edits replayed

    def g(self, sq: int) -> float:
        return (sq - self.load_seq) if sq > self.load_seq else (sq / self.load_seq - 1.0)

    def top(self, i: int) -> np.ndarray:
        return np.full(self.NC, self.y1) if i == 1 else self.E[i - 1]

    def advance(self, stop_op: int | None = None) -> None:
        """Replay the edits not yet replayed, up to stop_op (all of them when None)."""
        edits = self.x.edits
        while self.done < len(edits):
            e = edits[self.done]
            if stop_op is not None and e.op > stop_op:
                break
            self.done += 1
            self._edit(e)

    def _edit(self, e: Edit) -> None:
        x, edges, nkeys, coarse, load_seq = self.x, self.edges, self.nkeys, self.coarse, self.load_seq
        for f in e.add:
            self.meta.setdefault(f.number, f)
        if not self.started:
            if any(f.s1 > load_seq for f in e.add):
                self.started = True
            else:
                return
        removed: dict[int, list[int]] = {}
        for lv, n in e.remove:
            removed.setdefault(lv, []).append(n)
        if not e.remove:                                    # a flush: L0 files, exact windows
            for f in e.add:
                if f.level != 0:
                    continue
                self.l0[f.number] = (self.g(f.s0), self.g(f.s1))
                if self.want_rows and f.records > 0 and f.s1 > load_seq:
                    ov = cell_overlap(f.k0, f.k1, edges) * nkeys
                    K = ov.sum()
                    w, phi = window(f.s0, f.s1, load_seq)
                    cells = np.nonzero(ov)[0]
                    C = np.tile((1 - phi) * np.exp(-GRID * w), (len(cells), 1))
                    self.rows.append(_row(cells, ov[cells] / K, C, 1 - f.records / K, np.sqrt(K), coarse))
            return
        src = min(removed)
        dst = src + 1
        if src == 0:                                        # L0 merge: L1's young edge -> newest merged L0 write
            ws = [self.l0.pop(n) for n in removed[0] if n in self.l0]
            if ws:
                self.y1 = max(self.y1, max(hi for _lo, hi in ws))
        else:                                               # stretches the start-level files cover move down
            cov = np.zeros(self.NC)
            for n in removed[src]:
                if n in self.meta:
                    cov += cell_overlap(self.meta[n].k0, self.meta[n].k1, edges)
            moved = cov >= 0.5
            self.E[src, moved] = self.top(src)[moved]
        if not self.want_rows:
            return
        w, phi = split(self.E[dst], self.top(dst))
        for f in e.add:
            # A trivial move's file is scored again at its new level when this run created it (flush or merge,
            # before the seed too), as the diag code did (its lf held every file the run's LOG created).
            if f.level != dst or f.records <= 0 or (e.kind == "move" and f.number not in x.created):
                continue
            ov = cell_overlap(f.k0, f.k1, edges) * nkeys
            K = ov.sum()
            if K <= 0:
                continue
            cells = np.nonzero(ov)[0]
            C = (1 - phi[cells])[:, None] * np.exp(-GRID[None, :] * w[cells][:, None])
            self.rows.append(_row(cells, ov[cells] / K, C, 1 - f.records / K, np.sqrt(K), coarse))

    def state(self) -> dict:
        """The band state now (copies): E [levels x stretches], y1, the L0 files' windows newest first, the coarse
        stretch of each fine one, the stretch edges, the load's last sequence number."""
        return {"E": self.E.copy(), "y1": self.y1, "l0": sorted(self.l0.values(), key=lambda v: -v[1]),
                "coarse": self.coarse, "edges": self.edges, "load_seq": self.load_seq}


def replay(x: LiveInputs, stop_op: int | None = None, n_fine: int = N_FINE, n_coarse: int = N_COARSE,
           want_rows: bool = True):
    """The whole replay up to stop_op (all edits when None): (rows, state), see Replay."""
    rp = Replay(x, n_fine, n_coarse, want_rows)
    rp.advance(stop_op)
    return rp.rows, rp.state()


def fit(rows, n_coarse: int = N_COARSE, iters: int = 3000, mu: float = 0.0, start: np.ndarray | None = None):
    """Per coarse stretch, the mix a[c, j] >= 0 (sum 1) of write rates GRID that best explains the rows' targets:
    weighted least squares by accelerated projected gradient (diag realtree.fit_sparse), with an optional pull mu of
    each stretch to the all-stretch mean (the diagnosis ran mu = 0). start: a warm start (a previous turn's a).
    Returns a [n_coarse, len(GRID)], the weighted rms error, the number of rows."""
    J = len(GRID)
    if not rows:
        a = np.zeros((n_coarse, J))
        a[:, 0] = 1.0
        return a, None, 0
    idx = np.concatenate([r[0] for r in rows])
    Cg = np.concatenate([r[1] for r in rows])
    row = np.concatenate([np.full(len(r[0]), k) for k, r in enumerate(rows)])
    y = np.array([r[2] for r in rows])
    wt = np.array([r[3] for r in rows])
    wt = wt / wt.mean()
    F = len(rows)
    Sw = wt[row][:, None] * Cg
    yw = y * wt
    lam_mu = mu * F / n_coarse

    def model(a):
        return np.bincount(row, weights=np.sum(Sw * a[idx], axis=1), minlength=F)

    def AT(r):
        q = r[row][:, None] * Sw
        return np.stack([np.bincount(idx, weights=q[:, j], minlength=n_coarse) for j in range(J)], axis=1)

    v = np.random.default_rng(0).random((n_coarse, J))
    for _ in range(30):
        v = AT(model(v))
        v /= np.linalg.norm(v)
    step = 1.0 / (np.linalg.norm(AT(model(v))) + lam_mu)
    a = np.full((n_coarse, J), 1.0 / J) if start is None else start.copy()
    z, tk = a.copy(), 1.0
    for _ in range(iters):
        grad = AT(model(z) - yw) + lam_mu * (z - z.mean(axis=0, keepdims=True))
        a_new = project_simplex(z - step * grad)
        tk1 = (1 + np.sqrt(1 + 4 * tk * tk)) / 2
        z = a_new + (tk - 1) / tk1 * (a_new - a)
        a, tk = a_new, tk1
    r = model(a) - yw
    return a, float(np.sqrt(np.mean((r / wt) ** 2))), F


def read(path) -> LiveInputs:
    """A whole host log, as a live run would have read it by its end."""
    import json
    inputs = LiveInputs()
    with open(path) as handle:
        for line in handle:
            if line.strip():
                inputs.add(json.loads(line))
    return inputs


# ---------------------------------------------------------------------- layer 3: the band tree and the forecast
MIN_FILE_BYTES = 4096.0     # rangesim2's floor: a level or file holding less has nothing to move
# A warm-started heat fit (from the last fit) runs WARM_ITERS iterations, a cold one 3000 (the diag fit). Checked on
# the kept smoke run (diag livewarm.py, 2026-11-30): hidden steps per scan within 0-10% of a cold fit at every 200k
# operations, 0.1-0.4% by the run's end, a fifth of the time.
WARM_ITERS = 300


class LiveTree:
    """The band tree a forecast runs on: diag liveheat.TreeLive with RocksDB's file pick (LH_PICK=file) on
    rangesim2.Tree2, on the replay's stretches. Stretch c holds n[c, k] keys of write-rate class k (its keys times
    the fitted heat of its coarse stretch); level i >= 1 is the band [E[i, c], top(i)[c]] (L1's top is y1), each L0
    file and the memtable a band [lo, hi] over every stretch. keys[i, c] = U of level i's band, kept up to date as
    bands move, so a level's bytes and a job's pick read it instead of recomputing U.
    Hidden steps per turn, H = seeks x sum_c Sc[c] (sum over bands of U_band[c] - keys of c): diag TreeLive.hidden's
    sum over (c, k) of n S (copies - 1) regrouped by band (a stretch's heat sums to 1), so it is one pass over the
    stretches; the memtable and L0 bands cover every stretch, so their part is m . p(lo, hi), m = Sc n."""

    def __init__(self, a: np.ndarray, nkeys: np.ndarray, state: dict, Sc: np.ndarray, rec: float, now: float):
        self.n = nkeys[:, None] * a[state["coarse"]]
        self.nsum = self.n.sum(axis=1)
        self.Sc = np.asarray(Sc, dtype=np.float64)
        self.m = self.Sc @ self.n
        self.rec = float(rec)
        self.E = np.array(state["E"], dtype=np.float64)
        self.levels, self.ncell = self.E.shape
        self.y1 = float(state["y1"])
        self.l0 = [(float(lo), float(hi)) for lo, hi in state["l0"]]        # newest first
        self.tm = max([self.y1] + [hi for _lo, hi in self.l0])              # the memtable's oldest write
        self.now = max(self.tm, float(now))
        self.keys = np.zeros((self.levels, self.ncell))
        for i in range(1, self.levels):
            self.keys[i] = self.U(self.E[i], self.top(i))

    def top(self, i: int) -> np.ndarray:
        return np.full(self.ncell, self.y1) if i == 1 else self.E[i - 1]

    def U(self, lo: np.ndarray, hi: np.ndarray, cells: np.ndarray | None = None) -> np.ndarray:
        """Keys per stretch of the bands [lo, hi] (of the stretches `cells`, all when None)."""
        n = self.n if cells is None else self.n[cells]
        w, phi = split(lo, hi)
        return np.sum(n * (1.0 - (1.0 - phi[:, None]) * np.exp(-GRID[None, :] * w[:, None])), axis=1)

    def level_bytes(self, i: int) -> float:
        return self.rec * float(np.sum(self.keys[i]))

    def advance(self, puts_now: float) -> None:
        self.now = max(self.now, float(puts_now))

    def flush(self, puts_now: float) -> None:
        self.advance(puts_now)
        self.l0.insert(0, (self.tm, self.now))
        self.tm = self.now

    def l0_merge(self, nfiles: int) -> None:
        """The oldest nfiles L0 files merge into L1."""
        nfiles = min(int(nfiles), len(self.l0))
        if nfiles <= 0:
            return
        merged = self.l0[len(self.l0) - nfiles:]
        self.l0 = self.l0[:len(self.l0) - nfiles]
        self.y1 = max(hi for _lo, hi in merged)
        self.keys[1] = self.U(self.E[1], self.top(1))

    def push_file(self, i: int, nbytes: float):
        """One file-sized job out of Li (1 <= i < levels - 1): Li cut in key order into runs of stretches holding
        ~nbytes each (a stretch belongs to the file its middle falls in); the run of least overlap ratio (bytes below
        / bytes at Li; ties to the smaller key) moves down whole. Returns the moved stretches (a mask), or None when
        Li holds nothing to move."""
        top_i = self.top(i)
        ui = self.keys[i] * self.rec
        if ui.sum() <= MIN_FILE_BYTES:
            return None
        ui1 = self.keys[i + 1] * self.rec
        cum = np.cumsum(ui)
        fid = np.floor((cum - 0.5 * ui) / max(nbytes, 1.0)).astype(int)
        s0 = np.bincount(fid, weights=ui)
        s1 = np.bincount(fid, weights=ui1)
        ratio = np.where(s0 > MIN_FILE_BYTES, s1 / np.maximum(s0, 1e-9), np.inf)
        best = int(np.argmin(ratio))
        sel = (fid == best) & (ui > 0)
        cells = np.nonzero(sel)[0]
        self.E[i, cells] = top_i[cells]
        self.keys[i, cells] = 0.0
        self.keys[i + 1, cells] = self.U(self.E[i + 1, cells], self.E[i, cells], cells)
        return sel

    def hidden(self, seeks: float) -> float:
        """Hidden steps per turn for `seeks` scans per turn."""
        H = float(self.Sc @ (self.keys[1:].sum(axis=0) - self.nsum))
        for lo, hi in [(self.tm, self.now)] + self.l0:
            w, phi = split(np.array([lo]), np.array([hi]))
            H += float(self.m @ (1.0 - (1.0 - phi[0]) * np.exp(-GRID * w[0])))
        return float(seeks) * H

    def copy(self) -> "LiveTree":
        t = LiveTree.__new__(LiveTree)
        t.__dict__.update(self.__dict__)
        t.E = self.E.copy()
        t.keys = self.keys.copy()
        t.l0 = list(self.l0)
        return t


def sim_turn(tr: LiveTree, targets: list, K: int, puts: float, flush_puts: float, quantum: float,
             max_jobs: int = 10000) -> None:
    """diag rangesim2.sim_turn2: one turn of `puts` run puts under RocksDB's leveled loop. After every flush, while
    some level's score is >= 1 (L0: files / K; Li: bytes / target, index = level, 0 or missing = no target), one job
    on the level of the highest score: L0 merges whole into L1; Li moves one file of `quantum` bytes (file pick)."""
    end = tr.now + puts
    K = max(1, int(K))
    while tr.tm + flush_puts <= end:
        tr.flush(tr.tm + flush_puts)
        for _ in range(max_jobs):
            best, lv = 1.0, None
            s0 = len(tr.l0) / K
            if s0 >= best:
                best, lv = s0, 0
            for i in range(1, tr.levels - 1):
                c = targets[i] if i < len(targets) else 0.0
                if not c or c <= 0:
                    continue
                sc = tr.level_bytes(i) / c
                if sc > best:
                    best, lv = sc, i
            if lv is None:
                break
            if lv == 0:
                tr.l0_merge(len(tr.l0))
            elif tr.push_file(lv, quantum) is None:
                break           # nothing to move: the diag loop would repeat this no-op up to max_jobs
    tr.advance(end)


def forecast(tr: LiveTree, targets: list, K: int, turns: int, puts: float, flush_puts: float, quantum: float,
             scans: float) -> np.ndarray:
    """Hidden steps of each of the next `turns` turns from tr's state (tr is not changed)."""
    t = tr.copy()
    out = np.zeros(max(0, int(turns)))
    for k in range(len(out)):
        sim_turn(t, targets, K, puts, flush_puts, quantum)
        out[k] = t.hidden(scans)
    return out


class LiveReadModel:
    """The read model of one run from its own host log: read_model.ReadModel's role (level_bill3_a4 "model") with
    every input measured live. Each turn the trainer hands it the host-log records the turn closed; at a move it
    replays the new edits (Replay), refits the write heat when new files arrived (warm start from the last fit),
    builds the band tree (LiveTree) and forecasts the hidden steps of every remaining turn with the old and the new
    target. Pacing, as read_model.ReadModel and the diag forecast measured it: puts per turn (the last 64 turns'
    operations x puts per operation, keys written / operations of the newest h record), puts per flush (the last
    64 flushes' sequence-number windows), bytes per job out of a level >= 1 (the last 256; before any, the mean
    file a merge wrote), scans per turn (the last 16 turns). Until the run has flushed, written a file the fit can
    score and run a merge, it forecasts no change (zeros): a turn-1 move cannot be forecast."""

    def __init__(self, run_turns: int, n_fine: int = N_FINE, n_coarse: int = N_COARSE, iters: int = 3000,
                 warm_iters: int = WARM_ITERS, closed: str | None = None):
        if closed is not None and closed not in CF3_VARIANTS:
            raise ValueError(f"closed is None or one of {sorted(CF3_VARIANTS)}, not {closed!r}")
        self.closed = closed               # None: the simulation forecast; else cf3_forecast's variant
        self.cf3 = None                    # (turn, cf3_state)
        self.x = LiveInputs()
        self.run_turns = int(run_turns)
        self.n_fine, self.n_coarse = int(n_fine), int(n_coarse)
        self.iters, self.warm_iters = int(iters), int(warm_iters)
        self.rp: Replay | None = None
        self.a = None
        self.rms = None
        self.fitted = 0             # rows the last fit saw
        self.t = -1
        self.op1 = 0
        self.ops: list[float] = []         # operations per turn
        self.scans: list[float] = []       # scans per turn
        self.flush_w: list[float] = []     # puts per flush (sequence-number window)
        self.job_s: list[float] = []       # bytes per job out of a level >= 1
        self.kw = None                     # the newest h record's (op, keys written)
        self.tree = None                   # (turn, LiveTree)
        self.hold_cache = None

    def add(self, r: dict) -> None:
        self.x.add(r)
        kind = r.get("type")
        if kind == "flush_end" and r.get("out"):
            self.flush_w.append(max(int(o[5]) for o in r["out"]) - min(int(o[4]) for o in r["out"]) + 1.0)
        elif kind == "job_end" and _ok(r) and int(r.get("start_level", 0)) >= 1 and \
                int(r.get("output_level", 0)) > int(r["start_level"]) and float(r.get("s", 0)) > 0:
            self.job_s.append(float(r["s"]))
        elif kind == "h" and "kw" in r and int(r.get("op", 0)) > 0:
            self.kw = (int(r["op"]), int(r["kw"]))

    def turn(self, t: int, records, op0: int, op1: int, scans: float) -> None:
        """Turn t closed at operation op1 (from op0): its host-log records in file order (each record once over the
        run), its scans."""
        for r in records:
            self.add(r)
        self.ops.append(float(op1 - op0))
        self.scans.append(float(scans))
        self.op1 = int(op1)
        self.t = int(t)
        self.tree = None
        self.hold_cache = None

    def horizon(self) -> int:
        return max(0, self.run_turns - 1 - self.t)

    def put_ratio(self) -> float | None:
        return self.kw[1] / self.kw[0] if self.kw else None

    def quantum(self) -> float | None:
        if self.job_s:
            return float(np.mean(self.job_s[-256:]))
        out = [f.bytes for e in self.x.edits if e.kind == "merge" for f in e.add]
        return float(np.mean(out)) if out else None

    def state(self) -> LiveTree | None:
        """The band tree at the end of the last turn, or None until it can be built."""
        if self.tree is not None and self.tree[0] == self.t:
            return self.tree[1]
        if self.rp is None:
            if not self.x.usable or not any(e.kind == "flush" for e in self.x.edits):
                return None
            self.rp = Replay(self.x, self.n_fine, self.n_coarse)
        self.rp.advance()
        if len(self.rp.rows) != self.fitted:
            warm = self.a is not None
            self.a, self.rms, _ = fit(self.rp.rows, self.n_coarse, self.warm_iters if warm else self.iters,
                                      start=self.a)
            self.fitted = len(self.rp.rows)
        pr = self.put_ratio()
        if self.a is None or pr is None:
            return None
        now = self.kw[1] + (self.op1 - self.kw[0]) * pr
        tree = LiveTree(self.a, self.rp.nkeys, self.rp.state(), self.x.scan_heat(self.rp.edges),
                        self.x.record_bytes(), now)
        self.tree = (self.t, tree)
        return tree

    def curve(self, targets: list, K: int, horizon: int | None = None) -> np.ndarray:
        """Hidden steps per future turn (turns t+1 .. t+n) under `targets` held from now.
        Uses `horizon` if provided, otherwise remaining run turns (`self.horizon()`)."""
        n = self.horizon() if horizon is None else max(0, int(horizon))
        scans = float(np.mean(self.scans[-16:])) if self.scans else 0.0
        pr, q = self.put_ratio(), self.quantum()
        if n <= 0 or scans <= 0 or pr is None or q is None or not self.flush_w:
            return np.zeros(n)
        tree = self.state()
        if tree is None:
            return np.zeros(n)
        puts = float(np.mean(self.ops[-64:])) * pr
        fp = float(np.mean(self.flush_w[-64:]))
        if puts <= 0 or fp <= 0:
            return np.zeros(n)
        if self.closed is not None:
            if self.cf3 is None or self.cf3[0] != self.t:
                self.cf3 = (self.t, cf3_state(tree, self.n_coarse))
            return cf3_forecast(self.cf3[1], tree.rec, targets, K, n, puts, fp, scans, variant=self.closed)
        return forecast(tree, targets, K, n, puts, fp, q, scans)

    def move(self, targets: list, j: int, c_from: float, c_to: float, K: int,
             horizon: int | None = None) -> np.ndarray:
        """Extra hidden steps per future turn of level j's target c_from -> c_to, the other targets as given."""
        n = self.horizon() if horizon is None else max(0, int(horizon))
        hold = list(targets)
        hold[j] = float(c_from)
        key = (self.t, tuple(round(float(v)) for v in hold), int(K), n)
        if self.hold_cache is not None and self.hold_cache[0] == key:
            h0 = self.hold_cache[1]
        else:
            h0 = self.curve(hold, K, horizon=n)
            self.hold_cache = (key, h0)
        moved = list(hold)
        moved[j] = float(c_to)
        return self.curve(moved, K, horizon=n) - h0


# ---------------------------------------------------------------------- the closed-form forecast
# No simulation in a live run: the forecast of hidden scan steps is a formula of the turn ahead. Each level i >= 1 is
# ONE band of write ages [b_i, top_i] shared by every key (top_1 = L1's young edge, top_i = b_(i-1)); the deepest
# level holds the rest, down to -1 (the loaded tree). A band holds a key of rewrite rate lam with probability
# 1 - (1 - phi) exp(-lam w) (w run puts, phi loaded share in the band), so with n_k keys per rate class GRID_k a band
# holds U = sum_k n_k (1 - (1 - phi) exp(-GRID_k w)) keys and a level's edge b_i is the one-number solution of
# U(b_i, top_i) = target_i / bytes per record. Turn tau ahead: now + tau puts; L1's young edge trails it by the
# memtable and L0 (flush_puts (K + 1) / 2 on average). A level below its target cannot pass data down: its edge stays
# where it is (the fill freeze), and so do the edges below it, until its band holds its target. Hidden steps per turn
# = scans x sum_k m_k (copies per key - 1), m_k = scan passes per scan over class k's keys, copies = the memtable's
# band, the L0 files' (flush_puts wide each) and every level's. No state is carried from one turn to the next.

def band_keys(lo: np.ndarray, hi: np.ndarray, n: np.ndarray) -> np.ndarray:
    """Keys the bands [lo, hi] (arrays of turns) hold, n keys per rate class."""
    w, phi = split(lo, hi)
    return np.sum(n[None, :] * (1.0 - (1.0 - phi[:, None]) * np.exp(-GRID[None, :] * w[:, None])), axis=1)


def band_bottom(top: np.ndarray, keys: float, n: np.ndarray, iters: int = 60) -> np.ndarray:
    """The edge b in [-1, top] at which the band [b, top] holds `keys` keys (bisection; -1 when even [-1, top] holds
    fewer)."""
    lo = np.full(len(top), -1.0)
    hi = np.array(top, dtype=np.float64)
    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        more = band_keys(mid, top, n) > keys        # too many keys: the edge moves up (younger)
        lo = np.where(more, mid, lo)
        hi = np.where(more, hi, mid)
    return 0.5 * (lo + hi)


def cf_forecast(n: np.ndarray, m: np.ndarray, rec: float, sizes, y1: float, now: float, targets, K: int, turns: int,
                puts: float, flush_puts: float, scans: float) -> np.ndarray:
    """Hidden steps of each of the next `turns` turns under `targets` (bytes per level, index = level), from the
    tree's level bytes `sizes`, L1's young edge y1 and the puts so far `now` (see the block comment above)."""
    T = int(turns)
    if T <= 0:
        return np.zeros(0)
    sizes = [float(v) for v in sizes]
    bottom = max((i for i in range(1, len(sizes)) if sizes[i] > 0), default=0)
    if bottom == 0:
        return np.zeros(T)
    K = max(1, int(K))
    tau = np.arange(1, T + 1, dtype=np.float64)
    g = now + tau * puts
    top = np.maximum(y1, g - flush_puts * (K + 1) / 2.0)
    top0 = np.array([float(y1)])                                   # L1's young edge now
    copies = np.zeros((T, len(GRID)))
    for i in range(1, bottom + 1):
        if i == bottom:
            b = np.full(T, -1.0)
        else:
            b0 = band_bottom(top0, sizes[i] / rec, n)[0]           # the edge now, from the level's bytes
            c = targets[i] if i < len(targets) and targets[i] else sizes[i]
            b = np.maximum(band_bottom(top, c / rec, n), b0)       # below its target: no outflow, edge stays
            top0 = np.array([b0])
        w, phi = split(b, top)
        copies += 1.0 - (1.0 - phi[:, None]) * np.exp(-GRID[None, :] * w[:, None])
        top = b
    mem = 1.0 - np.exp(-GRID * (flush_puts / 2.0))                  # the memtable, half full on average
    l0 = (K - 1) / 2.0 * (1.0 - np.exp(-GRID * flush_puts))         # (K - 1) / 2 L0 files on average
    return float(scans) * ((copies + mem[None, :] + l0[None, :] - 1.0) @ m)


# ---------------------------------------------------------------------- closed form v3: the push rule
# Hidden scan steps over the turns ahead without a simulation. A level holds, per key stretch, the keys written since
# it last pushed that stretch; a stretch pushed every W puts holds the sawtooth mean of that (L1: the staircase of L0
# merges). Which stretches a level pushes follows RocksDB's least-overlap pick, in this order, until the level is back
# at its target:
#   1. holes: a stretch the level below has just pushed has nothing under it, so the level follows the level below's
#      pushes there (rate h = nu_(j+1));
#   2. ties: stretches over an empty level below (a partial bottom) go in key order, low keys first;
#   3. cut-off: a stretch is pushed once it holds (level below there) / rho_j. rho_j is either kappa x
#      target_(j+1) / target_j ("fixed") or kmed x the level's byte-weighted median ratio below / here ("median");
#      a cut-off it cannot reach means it is never pushed (it clogs);
#   4. drain: whatever is still over target leaves the other stretches evenly (the least-overlap pick's tail among
#      cold files, which coarse stretches cannot show).
# A level under its target pushes nothing (it fills). A stretch is pushed at most once per arrival: once per L0 merge
# at L1, at most as often as the level above pushes it below that. Levels are solved top-down, repeatedly
# (sweeps, optionally damped), each turn ahead on its own: no time stepping.
CF3_NF = 512
CF3_FMAX = 0.999
CF3_NW = 600
CF3_BIS = 24
CF3_VARIANTS = {"fixed": dict(cutoff="fixed", k=0.37, sweeps=4, damp=0.0),
                "median": dict(cutoff="median", k=0.45, sweeps=16, damp=0.7),
                # cut-off from the contents the solve itself holds (kappa x below / own), the drain
                # includes cycling stretches, and a level never over target never starts its clock
                "actual": dict(cutoff="actual", k=0.37, sweeps=6, damp=0.5, drain_all=True, reset_start=True)}


def _cf3_U(lo: np.ndarray, hi: np.ndarray, n: np.ndarray) -> np.ndarray:
    """keys of each coarse stretch with a write in the band [lo, hi] (n [C, G]; lo, hi [..., C])"""
    w, phi = split(lo, hi)
    return np.sum(n * (1.0 - (1.0 - phi[..., None]) * np.exp(-GRID * w[..., None])), axis=-1)


def _cf3_inv(top: np.ndarray, x: np.ndarray, n: np.ndarray, iters: int = 40) -> np.ndarray:
    """bottom edge of the band under `top` holding x keys per stretch"""
    lo = np.full(np.shape(top), -1.0)
    hi = np.array(top, dtype=np.float64)
    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        more = _cf3_U(mid, top, n) > x
        lo = np.where(more, mid, lo)
        hi = np.where(more, hi, mid)
    return 0.5 * (lo + hi)


def _cf3_stair(n: np.ndarray, W: np.ndarray, Wc: float) -> np.ndarray:
    """mean of U(k Wc), k = 0 .. m-1, m = max(1, W / Wc), the last step weighted by its fraction (W [C, F])"""
    m = np.maximum(1.0, W / Wc)
    Kc = np.ceil(m)
    wl = m - (Kc - 1.0)
    lam0 = GRID <= 0
    Km1 = (Kc - 1.0)[..., None]
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        geo = np.where(lam0, Km1, -np.expm1(-GRID * Wc * Km1) / np.where(lam0, 1.0, -np.expm1(-GRID * Wc)))
    per = ((Km1 - geo) + wl[..., None] * (1.0 - np.exp(-GRID * Km1 * Wc))) / m[..., None]
    return np.sum(n[:, None, :] * per, axis=-1)


def _cf3_sawtooth(n: np.ndarray, W: np.ndarray) -> np.ndarray:
    """mean keys held by a stretch pushed every W puts (W [C, F])"""
    lw = GRID[None, None, :] * W[..., None]
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        term = np.where(lw > 1e-12, -np.expm1(-lw) / np.where(lw > 1e-12, lw, 1.0), 1.0 - 0.5 * lw)
    return np.sum(n[:, None, :] * (1.0 - term), axis=2)


def _cf3_tables(n: np.ndarray, Wc: float) -> dict:
    """per stretch: the period W at which a band reaches a share f of its keys (f grid), and the cycle content at
    each period W on a log grid (sawtooth "b" for L2+, staircase "s" for L1)"""
    nC = n.sum(axis=1)
    f = np.linspace(0.0, CF3_FMAX, CF3_NF)
    wg = np.concatenate([[0.0], np.logspace(0, 13, 2000)])
    Uw = np.sum(n[:, None, :] * (1.0 - np.exp(-GRID[None, None, :] * wg[None, :, None])), axis=2)
    Uw = Uw / np.maximum(nC[:, None], 1e-12)
    Wf = np.zeros((len(nC), CF3_NF))
    for c in range(len(nC)):
        Wf[c] = np.interp(f, Uw[c], wg, right=np.inf)
    Wf[:, 0] = 0.0
    Wg = np.concatenate([[0.0], np.logspace(0, 13, CF3_NW)])
    Wrep = np.repeat(Wg[None, :], len(nC), 0)
    return dict(W=Wf, lg=np.log(np.maximum(Wg, 1e-300)), b=_cf3_sawtooth(n, Wrep), s=_cf3_stair(n, Wrep, Wc))


def _cf3_period(tb: dict, frac: np.ndarray) -> np.ndarray:
    """push period at which each stretch's band reaches the share frac of its keys (inf: never)"""
    pos = np.clip(frac, 0.0, CF3_FMAX) / CF3_FMAX * (CF3_NF - 1)
    i0 = np.floor(pos).astype(int)
    i1 = np.minimum(i0 + 1, CF3_NF - 1)
    t = pos - i0
    C = np.arange(frac.shape[1])[None, :]
    W0, W1 = tb["W"][C, i0], tb["W"][C, i1]
    fin = np.isfinite(W1)
    with np.errstate(invalid="ignore"):
        W = np.where(fin, W0 + t * (np.where(fin, W1, 0.0) - W0), np.where(t > 0, np.inf, W0))
    return np.where(frac >= CF3_FMAX, np.inf, W)


def _cf3_content(tb: dict, key: str, nu: np.ndarray, A: np.ndarray, tq: np.ndarray):
    """mean content of each stretch pushed at rate nu (per put), clocked from the level's start of pushing; A is
    what it holds if never pushed. Returns content, pushed share, period."""
    with np.errstate(divide="ignore"):
        W = np.where(nu > 0, 1.0 / np.maximum(nu, 1e-300), np.inf)
    T = tb[key]
    C = np.arange(W.shape[1])[None, :]
    fin = np.isfinite(W) & (W > 0)
    pos = np.interp(np.log(np.where(fin, W, 1.0)), tb["lg"][1:], np.arange(1, CF3_NW + 1, dtype=float))
    pos = np.where(fin, pos, 0.0)
    i0 = np.floor(pos).astype(int)
    i1 = np.minimum(i0 + 1, CF3_NW)
    Xc = np.where(fin, T[C, i0] + (pos - i0) * (T[C, i1] - T[C, i0]), 0.0)
    clk = np.clip(tq * nu, 0.0, 1.0)
    x = np.where(nu > 0, clk * np.minimum(Xc, A) + (1.0 - clk) * A, A)
    return x, clk, W


def _cf3_scale(fn, c: np.ndarray) -> np.ndarray:
    """per row s in [0, 1] with fn(s)[0].sum(axis=1) = c (fn's content falls as s rises)"""
    lo = np.zeros(len(c)); hi = np.ones(len(c))
    for _ in range(CF3_BIS):
        mid = 0.5 * (lo + hi)
        big = fn(mid[:, None])[0].sum(axis=1) > c
        lo = np.where(big, mid, lo)
        hi = np.where(big, hi, mid)
    return hi[:, None]


def cf3_level(A, below, c, tb, key, tq, rho, h, nC, cap, *, drain_all: bool = False):
    """One level at each turn ahead (rows): content x, push rate nu (per put), pushed share q, period W.
    A: keys per stretch if never pushed since the level started pushing; below: the level below's content;
    c: target in keys; rho: cut-off (scalar or [R, 1]); h: the level below's push rate; cap: most pushes per put.
    drain_all: step 4 also drains the cycling stretches, so crossing the cut-off never raises a stretch's content."""
    x = A.copy(); nu = np.zeros_like(A); q = np.zeros_like(A); W = np.full(A.shape, np.inf)
    over = A.sum(axis=1) > c
    if not over.any():
        return x, nu, q, W
    a, b, t_, hh, cp = A[over], below[over], tq[over][:, None], h[over], cap[over]
    if np.ndim(rho) == 2:
        rho = rho[over]
    cc = np.full(len(a), float(c))
    has = a > 1e-9

    def cont(v, m=slice(None)):
        return _cf3_content(tb, key, np.minimum(v, cp[m]), a[m], t_[m])

    # 1. holes
    nu_h = np.where(has, hh, 0.0)
    xa, ka, Wa = cont(nu_h)
    done = xa.sum(axis=1) <= cc
    s = np.ones((len(a), 1))
    if done.any():
        s_d = _cf3_scale(lambda z: cont(z * nu_h[done], done), cc[done])
        s[done] = s_d
        xa[done], ka[done], Wa[done] = cont(s_d * nu_h[done], done)
    nu_r = np.minimum(s * nu_h, cp)
    x_r, q_r, W_r = xa, ka, Wa
    # 2. ties over an empty level below, key order
    tie = has & (b <= 1e-9 * np.maximum(nC[None, :], 1.0)) & ~done[:, None]
    need = np.maximum(x_r.sum(axis=1) - cc, 0.0)[:, None]
    drop = np.where(tie, x_r, 0.0)
    cum = np.cumsum(drop, axis=1)
    share = np.where(tie, np.clip((need - (cum - drop)) / np.maximum(drop, 1e-12), 0.0, 1.0), 0.0)
    x_r = x_r - share * drop
    q_r = np.maximum(q_r, share)
    with np.errstate(divide="ignore"):
        nu_r = nu_r + np.where(share > 0, -np.log1p(-np.minimum(share, 1 - 1e-9)) / np.maximum(t_, 1.0), 0.0)
    W_r = np.where(share > 0, 0.0, W_r)
    done2 = x_r.sum(axis=1) <= cc + 1e-6
    # 3. the cut-off
    p = b / rho
    Wp = _cf3_period(tb, p / np.maximum(nC[None, :], 1e-12))
    cyc = has & ~tie & (p > 0) & (a >= p) & np.isfinite(Wp) & ~done2[:, None]
    nu_t = np.where(cyc, 1.0 / np.maximum(np.where(np.isfinite(Wp), Wp, 1.0), 1e-300), 0.0)
    base = nu_r.copy()

    def f(z, m=slice(None)):
        xx, kk, ww = cont(base[m] + z * nu_t[m], m)
        return np.where(share[m] > 0, x_r[m], xx), kk, ww

    xc = f(1.0)[0]
    under = (xc.sum(axis=1) < cc) & ~done2
    if under.any():
        s3 = _cf3_scale(lambda z: f(z, under), cc[under])
        xc[under] = f(s3, under)[0]
        nu_t[under] = s3 * nu_t[under]
    nu3 = np.minimum(base + nu_t, cp)
    _, kc, Wc_ = cont(nu3)
    x3 = np.where(done2[:, None], x_r, xc)
    q3 = np.where(done2[:, None], q_r, np.maximum(q_r, kc))
    W3 = np.where(done2[:, None], W_r, np.where(share > 0, 0.0, Wc_))
    nu3 = np.where(done2[:, None], nu_r, nu3)
    # 4. the rest drains evenly from stretches not cycling at the cut-off
    ex = np.maximum(x3.sum(axis=1) - cc, 0.0)[:, None]
    oth = (has & (share < 1.0)) if drain_all else (has & ~cyc & (share < 1.0))
    pool = np.where(oth, x3, 0.0).sum(axis=1)[:, None]
    fr = np.where(pool > 0, np.minimum(ex / np.maximum(pool, 1e-12), 1.0), 0.0)
    x4 = np.where(oth, x3 * (1.0 - fr), x3)
    nu_d = np.where(oth & (fr > 0), -np.log1p(-np.minimum(fr, 1 - 1e-9)) / np.maximum(t_, 1.0), 0.0)
    nu4 = nu3 + nu_d
    q4 = np.where(oth, np.maximum(q3, fr), q3)
    with np.errstate(divide="ignore"):
        W4 = np.where(oth & (fr > 0), np.minimum(W3, 1.0 / np.maximum(nu4, 1e-300)), W3)
    x[over], nu[over], q[over], W[over] = x4, nu4, q4, W4
    return x, nu, q, W


def cf3_state(tr: LiveTree, n_coarse: int = N_COARSE) -> dict:
    """The band tree summed onto coarse stretches: keys per rate class n [C, G], scan heat Sc [C], memtable/L0 key
    mix m [G], keys per level X [levels, C], L1's top edge y1 and now (puts)."""
    nf = tr.n.shape[0]
    cc = np.minimum((np.arange(nf) * n_coarse) // nf, n_coarse - 1)
    n = np.zeros((n_coarse, tr.n.shape[1]))
    np.add.at(n, cc, tr.n)
    nk = tr.n.sum(axis=1)
    Sc = np.bincount(cc, weights=tr.Sc * nk, minlength=n_coarse) / np.maximum(n.sum(axis=1), 1e-12)
    m = (tr.Sc[:, None] * tr.n).sum(axis=0)
    X = np.zeros((tr.E.shape[0], n_coarse))
    for i in range(1, tr.E.shape[0]):
        X[i] = np.bincount(cc, weights=tr.U(tr.E[i], tr.top(i)), minlength=n_coarse)
    return dict(n=n, Sc=Sc, m=m, X=X, y1=float(tr.y1), now=float(tr.now))


def cf3_forecast(st: dict, rec: float, targets, K: int, turns: int, puts: float, flush_puts: float, scans: float,
                 variant: str = "fixed", ntau: int = 48, at_taus=None, detail: bool = False):
    """Hidden scan steps per turn ahead (turns 1 .. `turns`) under `targets` (bytes per level) held, from cf3_state.
    variant: "fixed" (cut-off 0.37 x size ratio, 4 sweeps), "median" (0.45 x median ratio, 16 sweeps damped)
    or "actual" (0.37 x the solve's own content ratio, 6 damped sweeps, full drain, clock reset)."""
    v = CF3_VARIANTS[variant]
    drain_all = bool(v.get("drain_all", False))
    reset_start = bool(v.get("reset_start", False))
    T = int(turns)
    if T <= 0:
        return np.zeros(0)
    n, Sc, X = st["n"], st["Sc"], st["X"]
    nC = n.sum(axis=1)
    L = max((i for i in range(1, X.shape[0]) if X[i].sum() > 0), default=0)
    if L == 0:
        return np.zeros(T)
    K = max(1, int(K))
    Wc = max(1.0, K * flush_puts)
    tb = _cf3_tables(n, Wc)
    E = np.zeros((L + 1, len(nC)))
    E[0] = st["y1"]
    for i in range(1, L):
        E[i] = _cf3_inv(E[i - 1], X[i], n)
    E[L] = -1.0
    bottom0 = _cf3_U(E[L], E[L - 1], n)
    taus = (np.unique(np.round(np.linspace(1, T, min(T, ntau)))).astype(float) if at_taus is None
            else np.asarray(at_taus, float))
    nt = len(taus)
    tput = taus * puts
    top1 = np.repeat(np.maximum(st["y1"], st["now"] + tput - flush_puts * (K + 1) / 2.0)[:, None], len(nC), 1)
    x = [None] + [np.repeat(X[i][None, :], nt, axis=0) for i in range(1, L + 1)]
    nus = [np.zeros((nt, len(nC))) for _ in range(L + 2)]
    q = [None] * (L + 1)
    start = np.zeros(L + 1)

    def tgt(i):
        return float(targets[i]) if i < len(targets) and targets[i] else np.inf

    for sw in range(v["sweeps"]):
        Tj = top1
        for j in range(1, L):
            c = tgt(j) / rec
            A = _cf3_U(E[j][None, :], Tj, n)
            if v["cutoff"] == "median":
                own = x[j] if sw > 0 else A
                r = x[j + 1] / np.maximum(own, 1e-9)
                o = np.argsort(r, axis=1)
                wv = np.take_along_axis(own, o, axis=1)
                cw = np.cumsum(wv, axis=1) / np.maximum(wv.sum(axis=1, keepdims=True), 1e-12)
                k = np.argmax(cw >= 0.5, axis=1)
                med = np.take_along_axis(np.take_along_axis(r, o, axis=1), k[:, None], axis=1)
                rho = np.maximum(v["k"] * med, 1e-3)
            elif v["cutoff"] == "actual":
                own_s = x[j].sum(axis=1, keepdims=True) if sw > 0 else np.minimum(A.sum(axis=1, keepdims=True), c)
                bel_s = x[j + 1].sum(axis=1, keepdims=True)
                rho = np.maximum(v["k"] * bel_s / np.maximum(own_s, 1e-9), 1e-3)
            else:
                rho = v["k"] * tgt(j + 1) / tgt(j) if np.isfinite(tgt(j + 1)) else v["k"] * 10.0
            over = A.sum(axis=1) > c
            if over.any():
                k0 = int(np.argmax(over))
                start[j] = 0.0 if k0 == 0 else tput[k0 - 1] + (tput[k0] - tput[k0 - 1]) * 0.5
            elif reset_start:
                start[j] = tput[-1] + 1.0
            tq = np.maximum(tput - start[j], 0.0)
            cap = np.full(A.shape, 1.0 / Wc) if j == 1 else nus[j - 1]
            xj, nuj, q[j], W = cf3_level(A, x[j + 1], c, tb, "s" if j == 1 else "b", tq, rho, nus[j + 1], nC, cap,
                                         drain_all=drain_all)
            if sw == 0 or v["damp"] <= 0:
                x[j], nus[j] = xj, nuj
            else:
                x[j] = v["damp"] * x[j] + (1.0 - v["damp"]) * xj
                nus[j] = v["damp"] * nus[j] + (1.0 - v["damp"]) * nuj
            Wf = np.where(np.isfinite(W), W, 0.0)
            Y = np.where(np.isfinite(W), np.maximum(E[j][None, :], Tj - 0.5 * Wf), E[j][None, :])
            Tj = q[j] * Y + (1.0 - q[j]) * E[j][None, :]
        x[L] = X[L][None, :] + _cf3_U(E[L][None, :], Tj, n) - bottom0[None, :]
    copies = sum(x[j] for j in range(1, L + 1)) - nC[None, :]
    mem = 1.0 - np.exp(-GRID * (flush_puts / 2.0))
    l0 = (K - 1) / 2.0 * (1.0 - np.exp(-GRID * flush_puts))
    hid = scans * (copies @ Sc + float((mem + l0) @ st["m"]))
    out = np.interp(np.arange(1, T + 1, dtype=float), taus, hid)
    if detail:
        return out, dict(taus=taus, x=x, nu=nus, q=q, E=E)
    return out
