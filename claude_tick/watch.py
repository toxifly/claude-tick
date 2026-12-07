"""Turn probe results into events. State persists across tick restarts."""
import re
import time
from datetime import datetime

DEFAULTS = {
    "poll_s": 120,
    "keep_warm_s": 3240,
    "max_sleep_h": 24,
    "settle_s": 300,
    "overdue_grace_min": 30,
    "unreachable_after": 3,
    "quiet_wake_tokens": 7000,
    "keep_warm_bias": 1.0,
}


def parse_time(s):
    return datetime.strptime(s.strip(), "%Y-%m-%d %H:%M").timestamp() if s else None


def hhmm(t):
    return datetime.fromtimestamp(t).strftime("%H:%M")


def wid(w):
    """Per-job state resets when the job's name, log or done marker changes."""
    return f"{w['name']}|{w.get('log', '')}|{w.get('done', '')}"


def span(s):
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m"


class Evaluator:
    """Each condition reports once, then stays latched until it clears."""

    def __init__(self, cfg, state, now=None):
        self.cfg, self.st = cfg, state
        self.now = now or time.time()
        self.events, self.soft, self.notes = [], [], []
        for k in ("offsets", "latched", "fired", "grew", "idle_since", "fails", "done"):
            state.setdefault(k, {} if k != "latched" else [])

    def latch(self, key, msg, active):
        latched = self.st["latched"]
        if active and key not in latched:
            latched.append(key)
            self.events.append(msg)
        elif not active and key in latched:
            latched.remove(key)

    def host_result(self, host, ok):
        fails = self.st["fails"]
        fails[host] = 0 if ok else fails.get(host, 0) + 1
        limit = self.cfg["settings"]["unreachable_after"]
        self.latch(f"unreachable:{host}", f"{host or 'local'} unreachable x{fails[host]}",
                   fails[host] >= limit)

    def watch(self, w, r):
        name, key, o = w["name"], wid(w), self.st["offsets"]
        if "log" in r:
            size, mtime = r["log"]
            self.latch(f"missing:{name}", f"{name}: log missing", size < 0)
            if size >= 0:
                self._grew(w, size)
        self._stall(w, r)
        for h in r.get("hit", []):
            if w.get("fail") and re.search(w["fail"], h):
                self.events.append(f"{name} FAIL: {h.strip()[:160]}")
            elif w.get("done") and re.search(w["done"], h):
                self.st["done"][key] = True
                self.events.append(f"{name} done: {h.strip()[:160]}")
        finished = self.st["done"].get(key, False)
        for kind in ("tmux", "pgrep"):
            if kind in r:
                self.latch(f"{kind}:{name}", f"{name}: {kind} {w[kind]} gone",
                           not r[kind] and not finished)
        if r.get("new"):
            self.soft.append(f"{name} new: {' '.join(r['new'][:6])}")
        eta = parse_time(w.get("eta"))
        grace = self.cfg["settings"]["overdue_grace_min"] * 60
        self.latch(f"overdue:{name}", f"{name}: overdue (eta {w.get('eta')})",
                   bool(eta) and not finished and self.now > eta + grace)
        if "log" in r and r["log"][0] >= 0:
            o[key] = r["log"][0]

    def _grew(self, w, size):
        key, grew = wid(w), self.st["grew"]
        last = grew.get(key)
        if not last or last[0] != size:
            grew[key] = [size, self.now]

    def _stall(self, w, r):
        """Silence = newest mtime among `activity` files, else time since `log` last grew."""
        name, key, stall = w["name"], wid(w), w.get("stall_min")
        if r.get("act"):
            quiet = self.now - r["act"]
        elif key in self.st["grew"] and "log" in r:
            quiet = self.now - self.st["grew"][key][1]
        else:
            return
        self.latch(f"stalled:{name}", f"{name}: log silent {span(quiet)}",
                   bool(stall) and not self.st["done"].get(key) and quiet >= stall * 60)

    def gpus(self, host, rule, utils):
        below, need = rule.get("idle_below", 10), rule.get("idle_min", 15) * 60
        since = self.st["idle_since"]
        for idx, util in utils:
            key = f"{host or 'local'}#{idx}"
            if util < below:
                since.setdefault(key, self.now)
            else:
                since.pop(key, None)
            idle = self.now - since.get(key, self.now)
            self.latch(f"gpuidle:{key}", f"gpu {key} idle {span(idle)} ({util}%)",
                       util < below and idle >= need)

    def dues(self, dues):
        for d in dues:
            at, key = parse_time(d["at"]), f"{d['at']}|{d['what']}"
            if at and at <= self.now and key not in self.st["fired"]:
                self.st["fired"][key] = self.now
                self.events.append(f"due {d['at'][-5:]}: {d['what']}")

    def next_expected(self, cfg):
        times = [(parse_time(d["at"]), d["what"]) for d in cfg.get("due", [])
                 if f"{d['at']}|{d['what']}" not in self.st["fired"]]
        times += [(parse_time(w.get("eta")), f"{w['name']} eta") for w in cfg.get("watch", [])
                  if w.get("eta") and not self.st["done"].get(wid(w))]
        future = sorted((t, what) for t, what in times if t and t > self.now)
        return future[0] if future else (None, None)
