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
    "stall_min": 30,          # floor for the silence alarm; 0 disables it per job
    "stall_factor": 2.0,      # silence alarm at this multiple of the longest recent gap
    "stall_max_min": 240,     # ceiling for the learned silence threshold
    "busy_cores": 0.5,        # a job tree above this is working on the CPU
    "idle_cores": 0.1,        # a live job tree below this, with an idle GPU, is idle
    "job_idle_min": 20,
}
DEFAULT_ERRORS = (r"Traceback \(most recent call last\)|out of memory|CUDA error|"
                  r"Segmentation fault|core dumped|panicked at|FATAL")
GAPS_KEPT = 30


def parse_time(s):
    return datetime.strptime(s.strip(), "%Y-%m-%d %H:%M").timestamp() if s else None


def hhmm(t):
    return datetime.fromtimestamp(t).strftime("%H:%M")


def span(s):
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m"


def wid(w):
    """Per-job state resets when the job's name, log or done marker changes."""
    return f"{w['name']}|{w.get('log', '')}|{w.get('done', '')}"


def errors_pattern(w):
    return w.get("errors", DEFAULT_ERRORS) if w.get("log") else None


class Evaluator:
    """Each condition reports once, then stays latched until it clears."""

    def __init__(self, cfg, state, now=None):
        self.cfg, self.st, self.s = cfg, state, cfg["settings"]
        self.now = now or time.time()
        self.events, self.soft, self.status = [], [], {}
        for k in ("offsets", "fired", "grew", "act", "prog", "cpu", "idle_since",
                  "fails", "done"):
            state.setdefault(k, {})
        state.setdefault("latched", [])

    def latch(self, key, msg, active):
        latched = self.st["latched"]
        if active and key not in latched:
            latched.append(key)
            self.events.append(msg)
        elif not active and key in latched:
            latched.remove(key)

    def held(self, key, active, minutes):
        """True once `active` has held continuously for `minutes`."""
        since = self.st["idle_since"]
        if not active:
            since.pop(key, None)
            return False
        since.setdefault(key, self.now)
        return self.now - since[key] >= minutes * 60

    def host_result(self, host, ok):
        fails = self.st["fails"]
        fails[host] = 0 if ok else fails.get(host, 0) + 1
        self.latch(f"unreachable:{host}", f"{host or 'local'} unreachable x{fails[host]}",
                   fails[host] >= self.s["unreachable_after"])

    def watch(self, w, r, gpu):
        """gpu: the host's highest GPU utilisation, or None when not probed. It counts for
        this job only when one of the job's processes is on a GPU.
        Returns the job's CPU use in cores, or None when unknown."""
        name, key = w["name"], wid(w)
        if "cpu" in r and not r["cpu"][2]:
            gpu = None
        finished = self._lines(w, r)
        if "log" in r:
            self.latch(f"missing:{name}", f"{name}: log missing", r["log"][0] < 0)
            if r["log"][0] >= 0:
                self.st["offsets"][key] = r["log"][0]
        alive = [r[k] for k in ("tmux", "pgrep") if k in r]
        for kind in ("tmux", "pgrep"):
            if kind in r:
                self.latch(f"{kind}:{name}", f"{name}: {kind} {w[kind]} gone",
                           not r[kind] and not finished)
        cores = self._cores(key, r)
        busy = (cores or 0) >= self.s["busy_cores"] or (gpu or 0) >= 10
        load = " ".join(filter(None, [f"cpu {cores:.1f}" if cores is not None else "",
                                      f"gpu {gpu}%" if gpu is not None else ""]))
        if not finished:
            self._silence(w, r, load, busy)
            self._progress(w)
            idle = bool(alive) and all(alive) and cores is not None \
                and cores < self.s["idle_cores"] and (gpu or 0) < 10
            self.latch(f"idle:{name}", f"{name}: alive but idle {self.s['job_idle_min']}m+ ({load})",
                       self.held(f"job:{name}", idle, self.s["job_idle_min"]))
        if r.get("new"):
            self.soft.append(f"{name} new: {' '.join(r['new'][:6])}")
        eta = parse_time(w.get("eta"))
        self.latch(f"overdue:{name}", f"{name}: overdue (eta {w.get('eta')})",
                   bool(eta) and not finished and self.now > eta + self.s["overdue_grace_min"] * 60)
        prog = self.st["prog"].get(key)
        self.status[name] = " ".join(filter(None, [
            "done" if finished else "ok", load, prog[0][-40:].strip() if prog else ""]))
        return cores

    def _lines(self, w, r):
        name, key = w["name"], wid(w)
        errs = []
        for h in r.get("hit", []):
            line = h.strip()[:160]
            if w.get("fail") and re.search(w["fail"], h):
                self.events.append(f"{name} FAIL: {line}")
            elif w.get("done") and re.search(w["done"], h):
                self.st["done"][key] = True
                self.events.append(f"{name} done: {line}")
            elif errors_pattern(w) and re.search(errors_pattern(w), h):
                errs.append(line)
            elif w.get("progress") and re.search(w["progress"], h):
                self.st["prog"][key] = [line, self.now]
        if errs:
            more = f" (+{len(errs) - 1} more)" if len(errs) > 1 else ""
            self.soft.append(f"{name} error lines: {errs[0]}{more}")
        return self.st["done"].get(key, False)

    def _cores(self, key, r):
        if "cpu" not in r:
            self.st["cpu"].pop(key, None)
            return None
        secs, prev = r["cpu"][1], self.st["cpu"].get(key)
        self.st["cpu"][key] = [secs, self.now]
        if not prev or self.now <= prev[1]:
            return None
        return max(0.0, (secs - prev[0]) / (self.now - prev[1]))

    def _silence(self, w, r, load, busy):
        """The silence limit learns from the job's own gaps between writes."""
        name, key = w["name"], wid(w)
        floor = w.get("stall_min", self.s["stall_min"])
        if r.get("act"):
            last = r["act"]
        elif "log" in r and r["log"][0] >= 0:
            g = self.st["grew"].get(key)
            if not g or g[0] != r["log"][0]:
                self.st["grew"][key] = g = [r["log"][0], self.now]
            last = g[1]
        else:
            return
        a = self.st["act"].setdefault(key, {"t": last, "gaps": []})
        if last > a["t"]:
            a["gaps"] = (a["gaps"] + [last - a["t"]])[-GAPS_KEPT:]
            a["t"] = last
        limit = min(max(floor * 60, self.s["stall_factor"] * max(a["gaps"], default=0)),
                    self.s["stall_max_min"] * 60)
        quiet = self.now - a["t"]
        verdict = "still busy: hung?" if busy else "and idle"
        self.latch(f"stalled:{name}",
                   f"{name}: no output {span(quiet)} (limit {span(limit)}), {load} {verdict}",
                   bool(floor) and quiet >= limit)

    def _progress(self, w):
        name, key, need = w["name"], wid(w), w.get("progress_min")
        if not (w.get("progress") and need):
            return
        prog = self.st["prog"].setdefault(key, ["(none yet)", self.now])
        self.latch(f"noprogress:{name}",
                   f"{name}: no progress {span(self.now - prog[1])} (last: {prog[0][:80]})",
                   self.now - prog[1] >= need * 60)

    def gpus(self, host, rule, utils, busy_jobs):
        """A GPU is idle when it is below idle_below and no job on the host is busy on the
        CPU; past idle_max_min it alarms anyway, since a CPU phase that long is worth a look."""
        below = rule.get("idle_below", 10)
        for idx, util in utils:
            key = f"{host or 'local'}#{idx}"
            low = util < below
            free = self.held(f"gpu:{key}", low and not busy_jobs, rule.get("idle_min", 15))
            long = self.held(f"gpulong:{key}", low, rule.get("idle_max_min", 90))
            why = f"while {', '.join(busy_jobs)} on CPU" if busy_jobs else "no job busy"
            self.latch(f"gpuidle:{key}", f"gpu {key} idle ({util}%, {why})", free or long)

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
