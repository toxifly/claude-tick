"""Runs on the watched host (sent over ssh as source, stdlib only): one JSON line out.

Input (appended by probe.py as `main(<spec>)`):
  {"since": epoch, "sample_s": 2, "jobs": {id: {"log", "off", "pats": {kind: regex},
   "activity", "tmux", "pgrep", "inbox"}}}
"""
import glob
import json
import os
import re
import subprocess
import time

MAX_SCAN = 64 << 20
KEEP = {"fail": 20, "done": 5, "errors": 3}


def sh(*cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0


def scan(path, off, pats):
    """Match only complete lines after `off`; return the hits and the new offset."""
    try:
        size, mtime = os.path.getsize(path), os.path.getmtime(path)
    except OSError:
        return {"size": -1}
    out = {"size": size, "mtime": mtime, "off": size}
    if off is None:
        return out
    try:
        rx = {k: re.compile(p) for k, p in pats.items() if p}
    except re.error as e:
        return {**out, "off": off, "bad": str(e)}
    off = 0 if size < off else off
    if size - off > MAX_SCAN:
        off, out["skipped"] = size - MAX_SCAN, size - MAX_SCAN - off
    hits = {k: [] for k in KEEP}
    hits.update(nerrors=0, progress=None)
    pos = off
    with open(path, "rb") as f:
        f.seek(off)
        for raw in f:
            if not raw.endswith(b"\n"):
                break
            pos += len(raw)
            line = raw.decode(errors="replace").rstrip()
            for kind, r in rx.items():
                if not r.search(line):
                    continue
                if kind == "progress":
                    hits["progress"] = line
                elif kind == "errors":
                    hits["nerrors"] += 1
                if kind in KEEP and len(hits[kind]) < KEEP[kind]:
                    hits[kind].append(line)
                break
    return {**out, "off": pos, **hits}


def proc_table():
    kids, cpu = {}, {}
    hz = os.sysconf("SC_CLK_TCK")
    for p in os.listdir("/proc"):
        if not p.isdigit():
            continue
        try:
            with open(f"/proc/{p}/stat") as f:
                s = f.read()
        except OSError:
            continue
        fields = s[s.rfind(")") + 2:].split()
        kids.setdefault(int(fields[1]), []).append(int(p))
        cpu[int(p)] = sum(map(int, fields[11:15])) / hz  # utime stime cutime cstime
    return kids, cpu


def tree(roots, kids):
    seen, todo = set(), list(roots)
    while todo:
        p = todo.pop()
        if p not in seen:
            seen.add(p)
            todo += kids.get(p, [])
    return seen


def roots(job):
    """Root pids, plus alive flags for tmux/pgrep."""
    pids, alive = [], {}
    if job.get("tmux"):
        found = sh("tmux", "list-panes", "-s", "-t", "=" + job["tmux"], "-F", "#{pane_pid}").split()
        alive["tmux"] = bool(found)
        pids += found
    if job.get("pgrep"):
        found = sh("pgrep", "-x", job["pgrep"]).split()
        alive["pgrep"] = bool(found)
        pids += found
    return [int(p) for p in pids if p.isdigit()], alive


def gpus():
    utils = []
    for line in sh("nvidia-smi", "--query-gpu=index,utilization.gpu",
                   "--format=csv,noheader,nounits").splitlines():
        idx, _, util = line.partition(",")
        if util.strip().isdigit():
            utils.append([idx.strip(), int(util)])
    raw = sh("nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader").split()
    pids = {int(x) for x in raw if x.isdigit()}
    known = not raw or bool(pids)  # "[N/A]" and the like: pids hidden, can't attribute
    return utils, pids, known


def main(spec):
    jobs, res = spec["jobs"], {}
    utils, gpu_pids, pids_known = gpus()
    kids, cpu0 = proc_table()
    trees = {}
    for i, job in jobs.items():
        r = res[i] = {}
        if job.get("log"):
            r.update(scan(job["log"], job.get("off"), job.get("pats", {})))
        if job.get("activity"):
            r["act"] = max(map(mtime, glob.glob(job["activity"])), default=0)
        if job.get("inbox"):
            try:
                r["new"] = sorted(e.name for e in os.scandir(job["inbox"])
                                  if e.is_file() and e.stat().st_mtime > spec["since"])[:20]
            except OSError:
                r["new"] = []
        if job.get("tmux") or job.get("pgrep"):
            pids, r["alive"] = roots(job)
            if pids:
                trees[i] = tree(pids, kids)
                r["on_gpu"] = bool(trees[i] & gpu_pids) if pids_known else None
    if trees:
        dt = spec.get("sample_s", 2)
        time.sleep(dt)
        _, cpu1 = proc_table()
        for i, members in trees.items():
            used = sum(cpu1[p] - cpu0[p] for p in members if p in cpu0 and p in cpu1)
            res[i]["cores"] = round(max(0.0, used / dt), 2)
    print(json.dumps({"gpu": utils, "jobs": res}))
