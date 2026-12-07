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


def test_python_regexes_and_failures_not_crowded_out():
    log5 = TMP / "noisy.log"
    log5.write_text("start\n")
    watch('progress = \'step (?:\\d+)\'\nprogress_min = 60', log=log5)
    tick("run")
    lines = "\n".join(["STAGEFAILED here"] + [f"step {i}" for i in range(200)])
    log5.write_text(log5.read_text() + lines + "\n")
    out = tick("run")
    assert "job FAIL: STAGEFAILED here" in out, out


def test_check_shows_new_events_without_consuming_them():
    log6 = TMP / "check.log"
    log6.write_text("start\n")
    watch(log=log6)
    tick("run")
    log6.write_text(log6.read_text() + "exit[x]=1 STAGEFAILED\n")
    assert "job FAIL" in tick("check")
    assert "job FAIL" in tick("check")
    assert "job FAIL" in tick("run")


def evaluator(st, minute):
    from claude_tick.watch import DEFAULTS, Evaluator
    return Evaluator({"settings": dict(DEFAULTS)}, st, now=1_000_000 + minute * 60)


def test_gpu_idle_waits_while_a_job_works_on_the_cpu():
    rule = {"idle_below": 10, "idle_min": 15, "idle_max_min": 90}
    st = {}
    for minute, expect in ((0, False), (30, False), (91, True)):
        ev = evaluator(st, minute)
        ev.gpus("local", rule, [("0", 0)], ["job"])
        assert bool(ev.events) == expect, (minute, ev.events)
    st = {}
    for minute, expect in ((0, False), (16, True)):
        ev = evaluator(st, minute)
        ev.gpus("local", rule, [("0", 0)], [])
        assert bool(ev.events) == expect, (minute, ev.events)


def test_silence_limit_learns_normal_gaps_but_not_hangs():
    w = {"name": "j", "log": "/x", "stall_min": 30}
    st, t0 = {}, 1_000_000
    writes = {0: 0, 26: 25}  # a normal 25-minute gap, under the 30-minute floor
    last = 0
    for minute in range(0, 27, 2):
        last = writes.get(minute, last)
        evaluator(st, minute).job(w, {"act": t0 + last * 60}, None)
    ev = evaluator(st, 25 + 45)  # 45 min quiet, under 2 x 25
    ev.job(w, {"act": t0 + 25 * 60}, None)
    assert not ev.events, ev.events
    ev = evaluator(st, 25 + 51)
    ev.job(w, {"act": t0 + 25 * 60}, None)
    assert ev.events and "limit 50m" in ev.events[0], ev.events
    ev = evaluator(st, 25 + 53)  # the hang ends: its gap must not raise the limit
    ev.job(w, {"act": t0 + 77 * 60}, None)
    assert max(st["jobs"][next(iter(st["jobs"]))]["gaps"]) == 25 * 60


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
