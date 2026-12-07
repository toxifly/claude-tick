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
    "stall_min": 30,
    "stall_factor": 2.0,
    "stall_max_min": 240,
    "busy_cores": 0.5,
    "idle_cores": 0.1,
    "job_idle_min": 20,
}
DEFAULT_ERRORS = (r"Traceback \(most recent call last\)|out of memory|CUDA error|"
                  r"Segmentation fault|core dumped|panicked at|FATAL")
GAPS_KEPT = 30
BUSY_GPU = 10
RUNNING_ONLY = ("stalled", "idle", "noprogress", "overdue")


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


def patterns(w):
    """Python regexes in priority order: a line counts for the first kind it matches."""
    pats = {"fail": w.get("fail"), "done": w.get("done"),
            "errors": w.get("errors", DEFAULT_ERRORS), "progress": w.get("progress")}
    return {k: v for k, v in pats.items() if v}


class Evaluator:
    """Each condition reports once, then stays latched until it clears."""

    def __init__(self, cfg, state, now=None):
        self.cfg, self.st, self.s = cfg, state, cfg["settings"]
        self.now = now or time.time()
        self.events, self.soft, self.status = [], [], {}
        state.setdefault("jobs", {})
        state.setdefault("hosts", {})
        state.setdefault("fired", {})
        state.setdefault("latched", [])

    def latch(self, key, msg, active):
        latched = self.st["latched"]
        if active and key not in latched:
            latched.append(key)
            self.events.append(msg)
        elif not active and key in latched:
            latched.remove(key)

    def held(self, since, key, active, minutes):
        """True once `active` has held continuously for `minutes`; `since` stores the starts."""
        if not active:
            since.pop(key, None)
            return False
        since.setdefault(key, self.now)
        return self.now - since[key] >= minutes * 60

    def host_result(self, host, ok):
        h = self.st["hosts"].setdefault(host, {})
        h["fails"] = 0 if ok else h.get("fails", 0) + 1
        self.latch(f"unreachable:{host}", f"{host} unreachable x{h['fails']}",
                   h["fails"] >= self.s["unreachable_after"])

    def job(self, w, r, host_gpu):
        """Evaluate one job; returns its CPU use in cores (None when unknown)."""
        name = w["name"]
        js = self.st["jobs"].setdefault(wid(w), {})
        self._lines(w, r, js)
        if "size" in r:
            self.latch(f"missing:{name}", f"{name}: log missing", r["size"] < 0)
            js["off"] = r.get("off", js.get("off"))
        finished = js.get("done", False)
        for kind, up in r.get("alive", {}).items():
            self.latch(f"{kind}:{name}", f"{name}: {kind} {w[kind]} gone", not up and not finished)
        cores = r.get("cores")
        on_gpu = True if w.get("gpu") == "host" else r.get("on_gpu")
        gpu = None if on_gpu is False else host_gpu
        load = " ".join(filter(None, [f"cpu {cores:.1f}" if cores is not None else "",
                                      f"gpu {gpu}%" if gpu is not None else ""]))
        if finished:
            for kind in RUNNING_ONLY:
                self.latch(f"{kind}:{name}", "", False)
        else:
            busy = (cores or 0) >= self.s["busy_cores"] or (gpu or 0) >= BUSY_GPU
            self._silence(w, r, js, load, busy)
            self._progress(w, js)
            alive = r.get("alive", {})
            idle = bool(alive) and all(alive.values()) and cores is not None \
                and cores < self.s["idle_cores"] and (gpu or 0) < BUSY_GPU
            self.latch(f"idle:{name}", f"{name}: alive but idle {self.s['job_idle_min']}m+ ({load})",
                       self.held(js.setdefault("since", {}), "idle", idle, self.s["job_idle_min"]))
            eta = parse_time(w.get("eta"))
            self.latch(f"overdue:{name}", f"{name}: overdue (eta {w.get('eta')})",
                       bool(eta) and self.now > eta + self.s["overdue_grace_min"] * 60)
        if r.get("new"):
            self.soft.append(f"{name} new: {' '.join(r['new'][:6])}")
        prog = js.get("prog")
        self.status[name] = " ".join(filter(None, [
            "done" if finished else "ok", load, prog[0][-40:].strip() if prog else ""]))
        return cores

    def _lines(self, w, r, js):
        name = w["name"]
        self.latch(f"badpattern:{name}", f"{name}: bad pattern ({r.get('bad')})", "bad" in r)
        for line in r.get("fail", []):
            self.events.append(f"{name} FAIL: {line[:160]}")
        if r.get("done") and not js.get("done"):
            js["done"] = True
            self.events.append(f"{name} done: {r['done'][0][:160]}")
        if r.get("nerrors"):
            more = f" (+{r['nerrors'] - 1} more)" if r["nerrors"] > 1 else ""
            self.soft.append(f"{name} error lines: {r['errors'][0][:160]}{more}")
        if r.get("progress"):
            js["prog"] = [r["progress"], self.now]
        if r.get("skipped"):
            self.soft.append(f"{name}: skipped {r['skipped'] >> 20} MB of log unread")

    def _silence(self, w, r, js, load, busy):
        """The limit learns from the job's normal gaps between writes. Gaps that set off the
        alarm, or that span time when no tick was polling, are not learned."""
        name = w["name"]
        last = max(r.get("mtime", 0) if r.get("size", -1) >= 0 else 0, r.get("act", 0))
        floor = w.get("stall_min", self.s["stall_min"])
        if not last or not floor:
            return
        gaps = js.setdefault("gaps", [])
        limit = min(max(floor * 60, self.s["stall_factor"] * max(gaps, default=0)),
                    self.s["stall_max_min"] * 60)
        prev, seen = js.get("act"), js.get("seen", 0)
        if prev is not None and last > prev:
            if last - prev < limit and self.now - seen <= 3 * self.s["poll_s"]:
                js["gaps"] = (gaps + [last - prev])[-GAPS_KEPT:]
        js["act"] = max(last, prev or 0)
        js["seen"] = self.now
        quiet = self.now - js["act"]
        verdict = " ".join(filter(None, [load, "still busy: hung?" if busy else "and idle"]))
        self.latch(f"stalled:{name}",
                   f"{name}: no output {span(quiet)} (limit {span(limit)}), {verdict}",
                   quiet >= limit)

    def _progress(self, w, js):
        name, need = w["name"], w.get("progress_min")
        if not (w.get("progress") and need):
            return
        prog = js.setdefault("prog", ["", self.now])
        self.latch(f"noprogress:{name}",
                   f"{name}: no progress {span(self.now - prog[1])} (last: {prog[0][:80] or 'none yet'})",
                   self.now - prog[1] >= need * 60)

    def gpus(self, host, rule, utils, busy_jobs):
        """A GPU is idle when below idle_below while no job on the host is busy on the CPU;
        past idle_max_min it alarms anyway, since a CPU phase that long is worth a look."""
        since = self.st["hosts"].setdefault(host, {}).setdefault("since", {})
        below = rule.get("idle_below", 10)
        for idx, util in utils:
            key = f"{host}#{idx}"
            low = util < below
            free = self.held(since, f"free{idx}", low and not busy_jobs, rule.get("idle_min", 15))
            long = self.held(since, f"low{idx}", low, rule.get("idle_max_min", 90))
            why = f"while {', '.join(busy_jobs)} on CPU" if busy_jobs else "no job busy"
            self.latch(f"gpuidle:{key}", f"gpu {key} idle ({util}%, {why})", free or long)

    def dues(self, dues):
        for d in dues:
            at, key = parse_time(d["at"]), f"{d['at']}|{d['what']}"
            if at and at <= self.now and key not in self.st["fired"]:
                self.st["fired"][key] = self.now
                self.events.append(f"due {d['at'][-5:]}: {d['what']}")

    def next_expected(self):
        times = [(parse_time(d["at"]), d["what"]) for d in self.cfg.get("due", [])
                 if f"{d['at']}|{d['what']}" not in self.st["fired"]]
        times += [(parse_time(w.get("eta")), f"{w['name']} eta") for w in self.cfg.get("watch", [])
                  if w.get("eta") and not self.st["jobs"].get(wid(w), {}).get("done")]
        future = sorted((t, what) for t, what in times if t and t > self.now)
        return future[0] if future else (None, None)
