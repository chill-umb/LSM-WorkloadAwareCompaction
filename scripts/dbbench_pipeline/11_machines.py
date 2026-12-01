#!/usr/bin/env python3
"""Research loop, from the prime: drive every machine of a batch's spec.

  11_machines.py SPEC deploy | start | status | collect [--only m1,m2]

  deploy   every worker to the prime's committed code and the kit: refuses while the prime's code folders
           (rl_agent/, controller/, scripts/dbbench_pipeline/) or the fork have uncommitted changes, and a busy
           machine (db_bench running or the batch's tmux session open). Per worker: its uncommitted diffs saved
           once to ~/node_ops/<name>/pre-root.patch and pre-fork.patch; a git bundle of the root (from the
           worker's HEAD to the prime's) fetched (--no-recurse-submodules) and the branch reset to the prime's
           HEAD; the fork's bundle fetched and its commit checked out detached; both heads checked. Then the kit
           (the spec's folder) is copied to ~/node_ops/kits/<name>/ on every machine (the prime too), and
           10_run_batch.py --stub runs there: a machine whose stub does not end in EXIT=0 is named.
  start    10_run_batch.py in a tmux session named after the batch on every machine (a machine with
           "preflight": false in the spec runs with --no-preflight); a busy machine is refused.
  status   one line per machine: runs done, failed, the last block line, the log's last line.
  collect  on every machine 10_run_batch.py --summaries-only (prices the runs that have no run summary yet),
           then copies every run_summary.json to ~/node_ops/reports/<name>/runs/<machine>/ and runs 12_report.py.
SSH: user cc (the spec's "user" to change it), key MACHINES_SSH_KEY (default
~/.ssh/chameleon-cloud-experiment-key-pair.pem), ssh -n (no stdin: loops over machines would lose theirs)."""
from __future__ import annotations

import argparse
import io
import os
import re
import shlex
import socket
import subprocess
import sys
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PIPELINE = Path(__file__).resolve().parent
REPO = PIPELINE.parents[1]
sys.path.insert(0, str(PIPELINE / "lib"))
import batch_spec  # noqa: E402

KEY = Path(os.environ.get("MACHINES_SSH_KEY", "~/.ssh/chameleon-cloud-experiment-key-pair.pem")).expanduser()
REMOTE_REPO = "~/LSM-WorkloadAwareCompaction"
PY_REMOTE = f"{REMOTE_REPO}/.venv-dbbench/bin/python"
CODE_DIRS = ("rl_agent", "controller", "scripts/dbbench_pipeline")


def local_ips() -> set[str]:
    out = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()
    return set(out) | {"127.0.0.1", socket.gethostname()}


def is_local(machine: dict, ips=None) -> bool:
    return machine["ip"] in (ips if ips is not None else local_ips())


def sh(machine: dict, cmd: str, user: str = "cc", stdin: bytes | None = None, timeout=None):
    """Run a shell command on the machine (locally on the prime)."""
    if is_local(machine):
        argv = ["bash", "-c", cmd]
    else:
        argv = ["ssh", *([] if stdin is not None else ["-n"]), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                "-i", str(KEY), f"{user}@{machine['ip']}", cmd]
    return subprocess.run(argv, input=stdin, capture_output=True, timeout=timeout)


def git(*a, cwd=REPO) -> str:
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def busy_cmd(name: str) -> str:
    return (f"if pgrep -x db_bench >/dev/null || tmux has-session -t ={shlex.quote(name)} 2>/dev/null; "
            "then echo BUSY; else echo IDLE; fi")


def status_line(log: str) -> str:
    """runs done, failed, the last block line, the last line."""
    if not log.strip():
        return "no log"
    lines = log.splitlines()
    done = sum(1 for x in lines if re.search(r" rc=\d+$", x))
    failed = sum(1 for x in lines if re.search(r" rc=[1-9]\d*$", x) or re.match(r"(TTLCHECK|CONFIGCHECK|CHECK) FAIL", x)
                 or "DIFFERS" in x)
    block = next((x[24:110] for x in reversed(lines) if re.search(r"=== .* block \d+ ", x)), "")
    return f"runs {done}, fail lines {failed} | {block} | {lines[-1][:120]}"


def deploy(spec: dict, machines: list[dict], user: str) -> int:
    dirty = git("status", "--porcelain", "--untracked-files=no", "--", *CODE_DIRS)
    fork_dirty = git("status", "--porcelain", "--untracked-files=no", cwd=REPO / "lib" / "rocksdb")
    if dirty or fork_dirty:
        print(f"[11] refusing: the prime has uncommitted changes:\n{dirty}\n{fork_dirty}".rstrip(), file=sys.stderr)
        return 1
    root_head, fork_head = git("rev-parse", "HEAD"), git("rev-parse", "HEAD", cwd=REPO / "lib" / "rocksdb")
    kit = Path(spec["_dir"])
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for f in sorted(kit.iterdir()):
            if f.is_file():
                tar.add(f, arcname=f.name)
    kit_tar = buf.getvalue()
    name = spec["name"]

    def one(m) -> str:
        if sh(m, busy_cmd(name), user).stdout.decode().strip() != "IDLE":
            return "BUSY: not deployed"
        if not is_local(m):
            heads = sh(m, f"cd {REMOTE_REPO} && git rev-parse HEAD && git -C lib/rocksdb rev-parse HEAD", user)
            if heads.returncode:
                return "cannot read its heads: " + heads.stderr.decode()[-200:]
            w_root, w_fork = heads.stdout.decode().split()
            with tempfile.TemporaryDirectory() as tmp:
                bundles = []
                for label, have, want, cwd in (("root", w_root, root_head, REPO),
                                               ("fork", w_fork, fork_head, REPO / "lib" / "rocksdb")):
                    if have == want:
                        continue
                    path = Path(tmp) / f"{label}.bundle"
                    # HEAD (= want: the prime's commit) names the bundle's ref; a range of bare ids has none.
                    made = subprocess.run(["git", "bundle", "create", str(path), f"{have}..HEAD"], cwd=cwd,
                                          capture_output=True, text=True)
                    if made.returncode:
                        return f"{label} bundle {have[:9]}..{want[:9]} failed: {made.stderr[-200:]}"
                    bundles.append(path)
                state = f"~/node_ops/{name}"
                if bundles:
                    sh(m, f"mkdir -p {state}", user)
                    cp = subprocess.run(["scp", "-q", "-o", "BatchMode=yes", "-i", str(KEY), *map(str, bundles),
                                         f"{user}@{m['ip']}:node_ops/{name}/"], capture_output=True)
                    if cp.returncode:
                        return "bundle copy failed"
            script = f"""set -u
cd {REMOTE_REPO} || exit 1
mkdir -p {state}
[[ -f {state}/pre-root.patch ]] || git diff > {state}/pre-root.patch
[[ -f {state}/pre-fork.patch ]] || git -C lib/rocksdb diff > {state}/pre-fork.patch
if [[ -f {state}/root.bundle ]]; then git fetch -q --no-recurse-submodules {state}/root.bundle || exit 1; fi
git -c submodule.recurse=false reset -q --hard {root_head} || exit 1
if [[ -f {state}/fork.bundle ]]; then git -C lib/rocksdb fetch -q {state}/fork.bundle || exit 1; fi
git -C lib/rocksdb checkout -q -f --detach {fork_head} || exit 1
rm -f {state}/root.bundle {state}/fork.bundle
git update-index -q --refresh; git -C lib/rocksdb update-index -q --refresh
[[ $(git rev-parse HEAD) == {root_head} && $(git -C lib/rocksdb rev-parse HEAD) == {fork_head} ]] || {{ echo "heads wrong"; exit 1; }}
git -C lib/rocksdb diff-index --quiet HEAD || {{ echo "fork has changes"; exit 1; }}
[[ -z $(git status --porcelain --untracked-files=no -- {' '.join(CODE_DIRS)}) ]] || {{ echo "code has changes"; exit 1; }}
echo CODE_OK"""
            done = sh(m, f"bash -c {shlex.quote(script)}", user)
            if b"CODE_OK" not in done.stdout:
                return "code FAILED: " + (done.stdout + done.stderr).decode()[-300:]
        kit_dir = f"~/node_ops/kits/{name}"
        put = sh(m, f"rm -rf {kit_dir} && mkdir -p {kit_dir} && tar -C {kit_dir} -xzf -", user, stdin=kit_tar)
        if put.returncode:
            return "kit copy failed: " + put.stderr.decode()[-200:]
        stub = sh(m, f"cd {REMOTE_REPO} && rm -f ~/node_ops/{name}/stub.log && {PY_REMOTE} "
                     f"scripts/dbbench_pipeline/10_run_batch.py {kit_dir}/spec.json {m['name']} --stub; "
                     f"tail -n 1 ~/node_ops/{name}/stub.log; grep '^INVALID' ~/node_ops/{name}/stub.log | head -5",
                  user)
        out = stub.stdout.decode().strip()
        return ("ok: " if out.splitlines()[:1] == ["EXIT=0"] else "STUB FAILED: ") + out.replace("\n", " | ")[:300]

    with ThreadPoolExecutor(len(machines)) as pool:
        results = list(pool.map(one, machines))
    for m, r in zip(machines, results):
        print(f"{m['name']} {m['ip']}: {r}")
    return sum(not r.startswith("ok") for r in results)


def start(spec, machines, user) -> int:
    name, bad = spec["name"], 0
    for m in machines:
        flag = "" if m.get("preflight", True) else " --no-preflight"
        run = (f"cd {REMOTE_REPO} && {PY_REMOTE} scripts/dbbench_pipeline/10_run_batch.py "
               f"~/node_ops/kits/{name}/spec.json {m['name']}{flag}")
        cmd = (f"if pgrep -x db_bench >/dev/null || tmux has-session -t ={name} 2>/dev/null; then echo BUSY; "
               f"else tmux new-session -d -s {name} {shlex.quote(run)} && echo STARTED; fi")
        out = sh(m, cmd, user).stdout.decode().strip()
        bad += out != "STARTED"
        print(f"{m['name']} {m['ip']}: {out}")
    return bad


def status(spec, machines, user) -> int:
    for m in machines:
        log = sh(m, f"cat ~/node_ops/{spec['name']}.log 2>/dev/null", user).stdout.decode(errors="replace")
        print(f"{m['name']}: {status_line(log)}")
    return 0


def collect(spec, machines, user) -> int:
    name, dest = spec["name"], batch_spec.report_dir(spec) / "runs"

    def one(m) -> str:
        price = sh(m, f"cd {REMOTE_REPO} && {PY_REMOTE} scripts/dbbench_pipeline/10_run_batch.py "
                      f"~/node_ops/kits/{name}/spec.json {m['name']} --summaries-only", user)
        tar = sh(m, f"cd {REMOTE_REPO}/db/{name} && find . -name run_summary.json -print0 | tar --null -czf - -T -",
                 user)
        if tar.returncode:
            return "copy failed: " + tar.stderr.decode()[-200:]
        (dest / m["name"]).mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(tar.stdout), mode="r:gz") as t:
            t.extractall(dest / m["name"], filter="data")
        n = len(list((dest / m["name"]).rglob("run_summary.json")))
        return f"{n} run summaries" + ("" if price.returncode == 0 else " (pricing reported a problem; see its log)")

    with ThreadPoolExecutor(len(machines)) as pool:
        results = list(pool.map(one, machines))
    for m, r in zip(machines, results):
        print(f"{m['name']}: {r}")
    rc = subprocess.run([sys.executable, str(PIPELINE / "12_report.py"), str(Path(spec["_dir"]) / "spec.json")]).returncode
    return rc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("spec", type=Path)
    ap.add_argument("action", choices=("deploy", "start", "status", "collect"))
    ap.add_argument("--only", help="comma-separated machine names")
    a = ap.parse_args(argv)
    spec = batch_spec.load(a.spec)
    machines = spec["machines"]
    if a.only:
        want = set(a.only.split(","))
        machines = [m for m in machines if m["name"] in want]
    user = spec.get("user", "cc")
    return {"deploy": deploy, "start": start, "status": status, "collect": collect}[a.action](spec, machines, user)


if __name__ == "__main__":
    raise SystemExit(main())
