"""Run: python3 tests/test_review_gate.py  (scratch git repos only, ~2 s)."""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import review_gate as rg  # noqa: E402

TMP = Path(tempfile.mkdtemp())
ENV = {**os.environ, "XDG_STATE_HOME": str(TMP / "state")}


def sh(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def repo(name):
    """A clone of a fresh bare remote, with one pushed commit on main."""
    sh(TMP, "git", "init", "-q", "--bare", f"{name}.git")
    sh(TMP, "git", "clone", "-q", f"{name}.git", name)
    work = TMP / name
    for k, v in (("user.name", "t"), ("user.email", "t@t"), ("init.defaultBranch", "main")):
        sh(work, "git", "config", k, v)
    commit(work, "README.md", "# r\n")
    sh(work, "git", "push", "-q", "-u", "origin", "HEAD:main")
    return work


def commit(work, path, text, msg="change"):
    f = work / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    sh(work, "git", "add", path)
    sh(work, "git", "commit", "-q", "-m", msg)


def code(n, tag="x"):
    return "".join(f"{tag}{i} = {i}\n" for i in range(n))


def hook(work, command, event="PreToolUse", key="t1"):
    data = {"cwd": str(work), "hook_event_name": event, "tool_use_id": key,
            "tool_input": {"command": command}}
    out = subprocess.run([sys.executable, str(ROOT / "review_gate.py"), "hook"], env=ENV,
                         input=json.dumps(data), capture_output=True, text=True, check=True).stdout
    return json.loads(out)["hookSpecificOutput"] if out.strip() else None


def test_decisions_by_size_kind_and_sensitivity():
    w = repo("sizes")
    assert rg.decide(rg.plan(w))[0] == "clear"
    commit(w, "docs/guide.md", "words\n" * 500)
    assert rg.decide(rg.plan(w))[0] == "skip"
    commit(w, "util.py", code(10))
    assert rg.decide(rg.plan(w))[0] == "skip"
    commit(w, "deploy/run.sh", "echo hi\n")
    kind, msg = rg.decide(rg.plan(w))
    assert kind == "note" and "deploy/run.sh" in msg, msg
    commit(w, "app.py", code(40))
    kind, msg = rg.decide(rg.plan(w))
    assert kind == "review" and "51 changed code lines in 4 commits" in msg, msg
    assert rg.decide(rg.plan(w), bypass=True)[0] == "note"


def test_mark_amends_unpushed_head_and_the_next_range_starts_after_it():
    w = repo("mark")
    commit(w, "app.py", code(40))
    rg.mark(w)
    assert rg.TRAILER in sh(w, "git", "log", "-1", "--format=%B")
    assert sh(w, "git", "rev-list", "--count", "HEAD") == "2"  # amended, no extra commit
    assert rg.decide(rg.plan(w))[0] == "clear"
    commit(w, "more.py", code(35, "y"))
    p = rg.plan(w)
    assert p["lines"] == 35 and p["since"] == "the last review", p


def test_mark_on_a_pushed_head_adds_an_empty_commit():
    w = repo("pushed")
    commit(w, "app.py", code(40))
    sh(w, "git", "push", "-q")
    rg.mark(w)
    assert sh(w, "git", "log", "-1", "--format=%s") == "Review: no changes"


def test_upstream_code_pushed_without_review_stays_in_the_next_review():
    w = repo("bypass")
    commit(w, "a.py", code(40))
    rg.mark(w)
    sh(w, "git", "push", "-q")
    commit(w, "b.py", code(40, "b"))
    sh(w, "git", "push", "-q")  # e.g. REVIEW_GATE=skip, or pushed by hand
    commit(w, "c.py", code(5, "c"))
    assert rg.plan(w)["lines"] == 45


def test_other_remote_branches_are_the_baseline():
    w = repo("branches")
    sh(w, "git", "checkout", "-q", "-b", "develop")
    commit(w, "merged.py", code(200, "m"))
    sh(w, "git", "push", "-q", "-u", "origin", "develop")
    sh(w, "git", "checkout", "-q", "-b", "feature")
    commit(w, "feature.py", code(40, "f"))
    p = rg.plan(w)
    assert p["lines"] == 40 and list(p["code"]) == ["feature.py"], p


def test_push_detection():
    cases = {"git push": "/c", "cd /r && make && git push": "/r", "git -C /r push -q": "/r",
             'echo "git push"': None, "cd a; cd b && git push": "/c/a/b", "git pushx": None,
             "REVIEW_GATE=skip git push origin x": "/c"}
    for command, want in cases.items():
        got = rg.push_repo(command, "/c")
        assert (str(got) if got else None) == want, (command, got)


def test_hook_blocks_and_hands_notes_over_after_the_push():
    w = repo("hook")
    commit(w, "app.py", code(40))
    out = hook(w, "git push")
    assert out["permissionDecision"] == "deny" and "review-gate skill" in out["permissionDecisionReason"]
    assert hook(w, "REVIEW_GATE=skip git push", key="t2") is None  # allowed, note saved
    out = hook(w, "REVIEW_GATE=skip git push", event="PostToolUse", key="t2")
    assert "skipped on request" in out["additionalContext"], out
    assert hook(w, "REVIEW_GATE=skip git push", event="PostToolUse", key="t2") is None
    assert hook(w, "ls", key="t3") is None


def test_repo_config_extends_the_defaults():
    w = repo("config")
    commit(w, ".review-gate.toml", 'min_lines = 10\nsensitive = ["*/core/*"]\n')
    commit(w, "core/x.py", code(3))
    kind, msg = rg.decide(rg.plan(w))
    assert kind == "note" and "core/x.py" in msg and ".review-gate.toml" in msg, (kind, msg)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            t = time.time()
            fn()
            print(f"ok {name} ({time.time() - t:.1f}s)")
