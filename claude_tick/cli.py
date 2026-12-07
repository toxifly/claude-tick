"""claude-tick: a background waiter that wakes a Claude Code session with one line.

  tick run     poll until something needs the session, then print one line and exit
  tick last    print the line of the last finished run
  tick check   one poll, full detail, no latching (for the full check after DUE)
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
from .watch import DEFAULTS, Evaluator, hhmm, span, wid

TEMPLATE = Path(__file__).resolve().parent.parent / "examples" / "watch.toml"


def state_dir(session):
    root = os.environ.get("CLAUDE_TICK_HOME") or os.path.expanduser("~/.local/state/claude-tick")
    d = Path(root) / session
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_cfg(sd):
    with open(sd / "watch.toml", "rb") as f:
        cfg = tomllib.load(f)
    cfg["settings"] = {**DEFAULTS, **cfg.get("settings", {})}
    for w in cfg.get("watch", []):
        if "name" not in w:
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


def prune(cfg, st):
    names = {w["name"] for w in cfg.get("watch", [])}
    ids = {wid(w) for w in cfg.get("watch", [])}
    keep = lambda k: k.split(":", 1)[0] in ("unreachable", "gpuidle") or k.split(":", 1)[1] in names
    st["latched"] = [k for k in st.get("latched", []) if keep(k)]
    for k in ("offsets", "grew", "done"):
        st[k] = {i: v for i, v in st.get(k, {}).items() if i in ids}


def poll(cfg, st, now):
    """One probe per host. Returns the evaluator and a short per-item status."""
    ev = Evaluator(cfg, st, now)
    by_host = defaultdict(list)
    for i, w in enumerate(cfg.get("watch", [])):
        by_host[w.get("host", "")].append((i, w))
    gpu_rules = {g.get("host", ""): g for g in cfg.get("gpu", [])}
    for h in gpu_rules:
        by_host.setdefault(h, [])  # GPU-only hosts still get probed
    since = st.get("inbox_since", now)
    status = {}
    for host, items in by_host.items():
        offsets = {i: st["offsets"].get(wid(w)) for i, w in items}
        out = probe.run(host, probe.build_script(items, offsets, True, since))
        ev.host_result(host, out is not None)
        if out is None:
            status[host or "local"] = "unreachable"
            continue
        res = probe.parse(out)
        gpu = max((u for _, u in res["gpu"]), default=None)
        busy = []
        for i, w in items:
            if (ev.watch(w, res.get(i, {}), gpu) or 0) >= cfg["settings"]["busy_cores"]:
                busy.append(w["name"])
        if host in gpu_rules:
            ev.gpus(host, gpu_rules[host], res["gpu"], busy)
    status.update(ev.status)
    st["inbox_since"] = now
    ev.dues(cfg.get("due", []))
    return ev, status


def decide(cfg, st, session, now):
    s = cfg["settings"]
    ev = Evaluator(cfg, st, now)
    t, what = ev.next_expected(cfg)
    max_sleep = s["max_sleep_h"] * 3600
    wait = min(t - now, max_sleep) if t else max_sleep
    p = cost.plan(cost.read_session(session), wait, s["keep_warm_s"], s["quiet_wake_tokens"],
                  cost.idle_compaction_threshold(), s["keep_warm_bias"])
    cap = s["keep_warm_s"] if p.keep_warm or wait <= s["keep_warm_s"] else wait
    nxt = f"next {hhmm(t)} {what} ({span(t - now)})" if t else "nothing expected"
    return cap, p, nxt


def stop_previous(sd):
    try:
        pid = int((sd / "tick.pid").read_text())
        if pid != os.getpid() and b"tick.py" in Path(f"/proc/{pid}/cmdline").read_bytes():
            os.kill(pid, signal.SIGTERM)
    except (OSError, ValueError):
        pass
    (sd / "tick.pid").write_text(str(os.getpid()))


def finish(sd, line):
    (sd / "last").write_text(line + "\n")
    with open(sd / "history.log", "a") as f:
        f.write(line + "\n")
    print(line)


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
        settled = soft and (now - soft_since >= cfg["settings"]["settle_s"] or now - t0 >= cap)
        if ev.events or settled:
            finish(sd, " | ".join([f"DUE {hhmm(now)}", *ev.events, *soft]))
            return
        if now - t0 >= cap:
            parts = [", ".join(f"{k} {v}" for k, v in status.items()), nxt, p.summary()]
            finish(sd, " | ".join([f"NOTHING {hhmm(now)}", *filter(None, parts)]))
            return
        time.sleep(max(1, min(cfg["settings"]["poll_s"], cap - (now - t0))))


def cmd_check(sd, session):
    cfg, now = load_cfg(sd), time.time()
    st = copy.deepcopy(load_state(sd))
    prune(cfg, st)
    poll(cfg, st, now)  # the first sample only primes CPU readings
    time.sleep(3)
    now = time.time()
    ev, status = poll(cfg, st, now)
    cap, p, nxt = decide(cfg, st, session, now)
    print(f"{hhmm(now)} | " + ", ".join(f"{k} {v}" for k, v in status.items()))
    for w in cfg.get("watch", []):
        g = st["grew"].get(wid(w))
        age = f", log last grew {span(now - g[1])} ago" if g else ""
        done = ", done" if st["done"].get(wid(w)) else ""
        print(f"  {w['name']}{done}{age}")
    print("  new since last poll: " + ("; ".join(ev.events + ev.soft) or "nothing"))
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
    elif a.command == "plan":
        cfg, now = load_cfg(sd), time.time()
        cap, p, nxt = decide(cfg, load_state(sd), a.session, now)
        print(f"{nxt} | {p.summary()} | sleep cap {span(cap)}")


if __name__ == "__main__":
    main()
