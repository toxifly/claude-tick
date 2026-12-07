"""claude-tick: a background waiter that wakes a Claude Code session with one line.

  tick run     poll until something needs the session, then print one line and exit
  tick last    print the line of the last finished run
  tick check   one poll on a copy of the state, full detail (consumes nothing)
  tick plan    the keep-warm vs sleep decision with its numbers
  tick init    create the watch file for this session and print its path
"""
import argparse
import copy
import json
import os
import signal
import sys
import time
import tomllib
from collections import defaultdict
from pathlib import Path

from . import cost, probe
from .watch import DEFAULTS, Evaluator, hhmm, pace_text, patterns, span, wid

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "examples" / "watch.toml"


def state_dir(session):
    root = os.environ.get("CLAUDE_TICK_HOME") or os.path.expanduser("~/.local/state/claude-tick")
    d = Path(root) / session
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_cfg(sd):
    with open(sd / "watch.toml", "rb") as f:
        cfg = tomllib.load(f)
    cfg["settings"] = {**DEFAULTS, **cfg.get("settings", {})}
    if any("name" not in w for w in cfg.get("watch", [])):
        raise ValueError("every [[watch]] needs a name")
    return cfg


def load_state(sd):
    try:
        return json.loads((sd / "state.json").read_text())
    except (OSError, ValueError):
        return {}


def save_state(sd, st):
    tmp = sd / "state.json.tmp"
    tmp.write_text(json.dumps(st))
    tmp.replace(sd / "state.json")


def host_of(item):
    return item.get("host") or "local"


def prune(cfg, st):
    """Forget jobs and hosts that are no longer watched."""
    watches = cfg.get("watch", [])
    names = {w["name"] for w in watches}
    hosts = {host_of(x) for x in watches + cfg.get("gpu", [])}
    st["jobs"] = {k: v for k, v in st.get("jobs", {}).items() if k in {wid(w) for w in watches}}
    st["hosts"] = {k: v for k, v in st.get("hosts", {}).items() if k in hosts}
    owner = lambda k: k.split(":", 1)[1].split("#")[0]
    st["latched"] = [k for k in st.get("latched", []) if owner(k) in names | hosts]


def poll(cfg, st, now):
    """One probe per host; returns the evaluator and a short status per item."""
    ev = Evaluator(cfg, st, now)
    by_host = defaultdict(list)
    for w in cfg.get("watch", []):
        by_host[host_of(w)].append(w)
    gpu_rules = {host_of(g): g for g in cfg.get("gpu", [])}
    for h in gpu_rules:
        by_host.setdefault(h, [])
    status = {}
    for host, watches in by_host.items():
        spec = {"since": st.get("inbox_since", now), "jobs": {
            str(i): {"log": w.get("log"), "offs": st["jobs"].get(wid(w), {}).get("offs"),
                     "pats": patterns(w), "activity": w.get("activity"), "tmux": w.get("tmux"),
                     "pgrep": w.get("pgrep"), "inbox": w.get("inbox")}
            for i, w in enumerate(watches)}}
        res = probe.run(host, spec)
        ev.host_result(host, res is not None)
        if res is None:
            status[host] = "unreachable"
            continue
        host_gpu = max((u for _, u in res["gpu"]), default=None)
        busy = [w["name"] for i, w in enumerate(watches)
                if (ev.job(w, res["jobs"].get(str(i), {}), host_gpu) or 0) >= cfg["settings"]["busy_cores"]]
        if host in gpu_rules:
            ev.gpus(host, gpu_rules[host], res["gpu"], busy)
    st["inbox_since"] = now
    ev.dues(cfg.get("due", []))
    return ev, {**status, **ev.status}


def decide(cfg, st, session, now):
    s = cfg["settings"]
    t, what = Evaluator(cfg, st, now).next_expected()
    max_sleep = s["max_sleep_h"] * 3600
    wait = min(t - now, max_sleep) if t else max_sleep
    p = cost.plan(cost.read_session(session), wait, s["keep_warm_s"], s["quiet_wake_tokens"],
                  cost.idle_compaction_threshold(), s["keep_warm_bias"])
    cap = s["keep_warm_s"] if p.keep_warm or wait <= s["keep_warm_s"] else wait
    nxt = f"next {hhmm(t)} {what} ({span(t - now)})" if t else "nothing expected"
    return cap, p, nxt


def stop_previous(sd):
    """Stop this session's earlier `tick run`, however it was launched."""
    try:
        pid = int((sd / "tick.pid").read_text())
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode().split("\0")
        if pid != os.getpid() and "run" in argv and any(
                Path(a).name in ("tick", "tick.py") for a in argv[:2]):  # any version's copy
            os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError):
        pass
    (sd / "tick.pid").write_text(str(os.getpid()))


def finish(sd, line):
    (sd / "last").write_text(line + "\n")
    with open(sd / "history.log", "a") as f:
        f.write(line + "\n")
    print(line)


def status_line(status):
    return ", ".join(f"{k} {v}" for k, v in status.items())


def cmd_run(sd, session):
    stop_previous(sd)
    st, t0 = load_state(sd), time.time()
    cfg = load_cfg(sd)
    prune(cfg, st)
    cap, p, nxt = decide(cfg, st, session, t0)
    soft, soft_since = [], None
    while True:
        now = time.time()
        try:
            cfg = load_cfg(sd)
        except (OSError, ValueError) as e:
            finish(sd, f"DUE {hhmm(now)} | watch.toml unreadable: {e}")
            return
        ev, status = poll(cfg, st, now)
        save_state(sd, st)
        if ev.soft:
            soft += ev.soft
            soft_since = soft_since or now
        timed_out = now - t0 >= cap
        if ev.events or (soft and (now - soft_since >= cfg["settings"]["settle_s"] or timed_out)):
            finish(sd, " | ".join([f"DUE {hhmm(now)}", *ev.events, *soft]))
            return
        if timed_out:
            parts = [status_line(status), nxt, p.summary()]
            finish(sd, " | ".join([f"NOTHING {hhmm(now)}", *filter(None, parts)]))
            return
        time.sleep(max(1, min(cfg["settings"]["poll_s"], cap - (now - t0))))


def review(w):
    """Watch-file gaps that let a hang or a wrong ETA slip through. `skip_checks` in the
    watch entry lists the ones that don't apply."""
    checks = {
        "progress": w.get("log") and not w.get("progress") and
        "no `progress`: a heartbeat line keeps the log growing through a hang; "
        "match a line printed only when work completes",
        "count": w.get("log") and not w.get("count") and
        "no `count`: the finish can't be projected nor the `eta` checked; "
        "match the job's done/total line",
        "eta": not w.get("eta") and not w.get("done") and
        "no `eta` or `done`: nothing marks the end of this job",
        "process": not (w.get("tmux") or w.get("pgrep")) and
        "no `tmux` or `pgrep`: a crash, an idle process or its CPU load can't be seen",
    }
    skip = set(w.get("skip_checks", []))
    return [f"{msg} (skip_checks = [\"{k}\"] if it doesn't apply)"
            for k, msg in checks.items() if msg and k not in skip]


def cmd_check(sd, session):
    cfg, now = load_cfg(sd), time.time()
    st = copy.deepcopy(load_state(sd))
    prune(cfg, st)
    ev, status = poll(cfg, st, now)
    cap, p, nxt = decide(cfg, st, session, now)
    print(f"{hhmm(now)} | {status_line(status)}")
    for w in cfg.get("watch", []):
        js = st["jobs"].get(wid(w), {})
        parts = [w["name"], "done" if js.get("done") else "", pace_text(js)]
        for key, label in (("silence", "quiet"), ("progress", "since progress")):
            g = js.get(key, {})
            if g.get("last"):
                gap = f", longest normal gap {span(max(g['gaps']))}" if g.get("gaps") else ""
                parts.append(f"{label} {span(now - g['last'])}{gap}")
        print("  " + ", ".join(filter(None, parts)))
        for problem in review(w):
            print(f"    warning: {problem}")
    print("  new since the last poll: " + ("; ".join(ev.events + ev.soft) or "nothing"))
    print("  active conditions: " + (", ".join(st["latched"]) or "none"))
    print(f"  {nxt} | {p.summary()} | sleep cap {span(cap)}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="tick", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["run", "last", "check", "plan", "init", "path"])
    ap.add_argument("--session", default=os.environ.get("CLAUDE_CODE_SESSION_ID"))
    a = ap.parse_args(argv)
    if not a.session:
        sys.exit("no session id: run inside a Claude Code session or pass --session")
    sd = state_dir(a.session)
    watch = sd / "watch.toml"
    if a.command in ("init", "path"):
        if a.command == "init" and not watch.exists():
            watch.write_text(TEMPLATE.read_text())
        print(watch)
    elif a.command == "last":
        print((sd / "last").read_text().strip() if (sd / "last").exists() else "no run yet")
    elif not watch.exists():
        sys.exit(f"no watch file; run `tick init` and edit {watch}")
    elif a.command == "run":
        cmd_run(sd, a.session)
    elif a.command == "check":
        cmd_check(sd, a.session)
    else:
        cap, p, nxt = decide(load_cfg(sd), load_state(sd), a.session, time.time())
        print(f"{nxt} | {p.summary()} | sleep cap {span(cap)}")


if __name__ == "__main__":
    main()
