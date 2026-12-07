"""Run: python3 tests/test_tick.py  (local probes only, ~15 s)."""
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from claude_tick import cost  # noqa: E402

TMP = Path(tempfile.mkdtemp())
ENV = {**os.environ, "CLAUDE_TICK_HOME": str(TMP / "state"), "CLAUDE_CODE_SESSION_ID": "test"}
LOG = TMP / "run.log"
WATCH = TMP / "state" / "test" / "watch.toml"


def tick(cmd, timeout=30):
    p = subprocess.run([sys.executable, str(ROOT / "tick.py"), cmd], env=ENV,
                       capture_output=True, text=True, timeout=timeout)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def watch(extra="", settings="poll_s = 1\nkeep_warm_s = 3", log=None):
    WATCH.parent.mkdir(parents=True, exist_ok=True)
    WATCH.write_text(f"""[settings]\n{settings}\n
[[watch]]
name = "job"
log = "{log or LOG}"
done = "STAGEDONE"
fail = 'STAGEFAILED|exit\\[[^]]*\\]=[1-9]'
{extra}
""")


def append_later(text, delay=1.5, log=None):
    subprocess.Popen(["bash", "-c", f"sleep {delay}; printf '%s\\n' '{text}' >> {log or LOG}"])


def test_old_failures_are_baseline_and_new_ones_wake():
    LOG.write_text("exit[old]=1\n")
    watch()
    out = tick("run")
    assert out.startswith("NOTHING"), out
    append_later("exit[execute]=3")
    out = tick("run")
    assert out.startswith("DUE") and "job FAIL: exit[execute]=3" in out, out


def test_done_wakes_and_silences_the_process_alarm():
    watch('pgrep = "no-such-proc-xyz"')
    out = tick("run")
    assert "pgrep no-such-proc-xyz gone" in out, out
    out = tick("run")
    assert out.startswith("NOTHING"), out  # latched: reported once
    append_later("STAGEDONE 47")
    assert "job done: STAGEDONE 47" in tick("run")


def test_stall_and_due():
    log2 = TMP / "stage2.log"
    log2.write_text("start\n")
    past = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() - 120))
    watch("stall_min = 0.03", "poll_s = 1\nkeep_warm_s = 4", log=log2)
    WATCH.write_text(WATCH.read_text() + f'\n[[due]]\nat = "{past}"\nwhat = "read it"\n')
    out = tick("run")
    assert "due" in out and "read it" in out, out
    out = tick("run")
    assert "job: no output" in out and "read it" not in out, out


def fake_proc(name, args):
    exe = TMP / name
    exe.write_bytes(Path(args[0]).read_bytes())
    exe.chmod(0o755)
    return subprocess.Popen([str(exe), *args[1:]])


def test_silent_log_with_busy_cpu_is_a_suspected_hang():
    log3 = TMP / "hang.log"
    log3.write_text("start\n")
    p = fake_proc("tickbusyjob", ["/bin/bash", "-c", "while :; do :; done"])
    try:
        watch('pgrep = "tickbusyjob"\nstall_min = 0.05', "poll_s = 1\nkeep_warm_s = 8", log=log3)
        out = tick("run")
        assert "no output" in out and "still busy: hung?" in out, out
    finally:
        p.kill()


def test_alive_but_idle_job_and_error_lines():
    log4 = TMP / "idle.log"
    log4.write_text("start\n")
    p = fake_proc("tickidlejob", ["/bin/bash", "-c", "sleep 60; :"])
    try:
        watch('pgrep = "tickidlejob"\nstall_min = 0',
              "poll_s = 1\nkeep_warm_s = 8\njob_idle_min = 0.03\nsettle_s = 2", log=log4)
        out = tick("run")
        assert "job: alive but idle" in out, out
        append_later("CUDA error: an illegal memory access", delay=0.5, log=log4)
        out = tick("run")
        assert "job error lines: CUDA error" in out, out
    finally:
        p.kill()


def test_gpu_idle_waits_while_a_job_works_on_the_cpu():
    from claude_tick.watch import DEFAULTS, Evaluator
    cfg, st = {"settings": dict(DEFAULTS)}, {}
    rule = {"idle_below": 10, "idle_min": 15, "idle_max_min": 90}
    for minute, busy, expect in ((0, ["job"], False), (30, ["job"], False), (91, ["job"], True)):
        ev = Evaluator(cfg, st, now=1_000_000 + minute * 60)
        ev.gpus("", rule, [("0", 0)], busy)
        assert bool(ev.events) == expect, (minute, ev.events)
    st = {}
    for minute, expect in ((0, False), (16, True)):
        ev = Evaluator(cfg, st, now=1_000_000 + minute * 60)
        ev.gpus("", rule, [("0", 0)], [])
        assert bool(ev.events) == expect, (minute, ev.events)


def test_silence_limit_learns_from_the_jobs_own_gaps():
    from claude_tick.watch import DEFAULTS, Evaluator
    cfg, st = {"settings": dict(DEFAULTS)}, {}
    w = {"name": "j", "log": "/x", "stall_min": 30}
    t0 = 1_000_000
    for minute, act in ((0, t0), (50, t0 + 45 * 60), (60, t0 + 45 * 60)):
        Evaluator(cfg, st, now=t0 + minute * 60).watch(w, {"act": act}, None)
    ev = Evaluator(cfg, st, now=t0 + 120 * 60)  # 75 min quiet, below 2 x 45 min
    ev.watch(w, {"act": t0 + 45 * 60}, None)
    assert not ev.events, ev.events
    ev = Evaluator(cfg, st, now=t0 + 140 * 60)
    ev.watch(w, {"act": t0 + 45 * 60}, None)
    assert ev.events and "limit 1h30m" in ev.events[0], ev.events


def test_plan_prefers_compaction_only_for_long_waits():
    s = cost.Session(context=200_000, model="claude-opus-5-5", post_compact=80_000, summary_out=7_000)
    short = cost.plan(s, 3 * 3600, 3240)
    long = cost.plan(s, 16 * 3600, 3240)
    assert short.keep_warm and not long.keep_warm, (short, long)
    assert long.cold_kind == "compact"
    small = cost.Session(context=60_000, model="claude-opus-5-5", post_compact=80_000, summary_out=7_000)
    assert cost.plan(small, 16 * 3600, 3240, idle_threshold=100_000).cold_kind == "cold"
    fable = cost.Session(context=200_000, model="claude-fable-5-2", post_compact=80_000, summary_out=7_000)
    assert cost.plan(fable, 12 * 3600, 3240).keep_warm


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            t = time.time()
            fn()
            print(f"ok {name} ({time.time() - t:.1f}s)")
