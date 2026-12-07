"""Run: python3 plugins/review-gate/tests/test_review_gate.py  (scratch git repos only, ~2 s)."""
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


def sh(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def repo(name):
    """A clone of a fresh bare remote, with one pushed commit on main."""
    sh(TMP, "git", "init", "-q", "--bare", f"{name}.git")
    sh(TMP, "git", "clone", "-q", f"{name}.git", name)
    work = TMP / name
    sh(work, "git", "symbolic-ref", "HEAD", "refs/heads/main")
    for k, v in (("user.name", "t"), ("user.email", "t@t")):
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


def hook(work, command, event="PreToolUse", key="toolu_1"):
    data = {"cwd": str(work), "hook_event_name": event, "tool_use_id": key,
            "tool_input": {"command": command}}
    out = subprocess.run([sys.executable, str(ROOT / "review_gate.py"), "hook"],
                         input=json.dumps(data), capture_output=True, text=True, check=True,
                         env={**os.environ, "XDG_STATE_HOME": str(TMP / "state")}).stdout
    return json.loads(out) if out.strip() else None


def context(work, command):
    """What Claude is told after the push: the Pre hook saves it, the Post hook hands it over."""
    assert hook(work, command) is None
    out = hook(work, command, "PostToolUse")
    assert hook(work, command, "PostToolUse") is None  # handed over once
    return out and out["hookSpecificOutput"]["additionalContext"]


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
    cases = {"git push": [("/c", False)], "cd /r && make && git push": [("/r", False)],
             "git -C /r push -q": [("/r", False)], 'echo "git push"': [],
             "cd a; cd b && git status && git push": [("/c/a/b", False)], "git pushx": [],
             "REVIEW_GATE=skip git push origin x": [("/c", True)],
             "git -c core.x=1 --no-pager push": [("/c", False)],
             'cd "/my dir" && git push': [("/my dir", False)],
             "bash -c 'cd /r && git push'": [("/r", False)],
             "cd /r\ngit push": [("/r", False)], "ls | grep push": [],
             "make &&\ngit push": [("/c", False)], "(cd /r);\ngit push": [("/c", False)],
             "make \\\n  && git push": [("/c", False)],
             "sudo -u bot git push": [("/c", False)], "timeout 60 git push": [("/c", False)],
             "nice -n 5 env -C /r git push": [("/r", False)],
             "bash -lc 'cd /r && git push'": [("/r", False)],
             "D=/r; cd $D && git push": [("/r", False)], "cd ${HOME}/r && git push":
                 [(f"{Path.home()}/r", False)], "cd $(git rev-parse --show-toplevel) && git push":
                 [("/c", False)], "export REVIEW_GATE=skip; git push": [("/c", True)],
             "cat > ship.sh <<'EOF'\ngit push\nEOF\nchmod +x ship.sh": [],
             "cd /r && bash <<EOF\ngit push\nEOF": [("/r", False)], "cat <<<push": [],
             "for r in a b; do git -C /r push; done": [("/r", False)],
             "if git push; then echo ok; fi": [("/c", False)]}
    for command, want in cases.items():
        got = [(str(d), b) for d, b in rg.pushes(command, "/c")]
        assert got == want, (command, got)


def test_hook_denies_unreviewed_pushes_and_hands_notes_to_claude_after_the_push():
    w = repo("hook")
    commit(w, "app.py", code(40))
    out = hook(w, "git push")["hookSpecificOutput"]
    assert out["permissionDecision"] == "deny" and "review-gate skill" in out["permissionDecisionReason"]
    assert "without review on request" in context(w, "REVIEW_GATE=skip git push")
    assert context(w, "ls") is None and context(TMP, "git push") is None  # not a push; not a repo
    out = hook(w, "REVIEW_GATE=skip git push", key="")
    assert "without review on request" in out["systemMessage"]  # no id to hand it over by
    out = subprocess.run([sys.executable, str(ROOT / "review_gate.py"), "hook"], input="nonsense",
                         capture_output=True, text=True)
    assert out.returncode == 0 and "review-gate failed" in out.stdout, out


def test_every_reviewed_branch_is_excluded_after_a_merge():
    w = repo("merge")
    sh(w, "git", "checkout", "-q", "-b", "a")
    commit(w, "a.py", code(40, "a"))
    rg.mark(w)
    sh(w, "git", "checkout", "-q", "-b", "b", "HEAD~1")
    commit(w, "b.py", code(40, "b"))
    rg.mark(w)
    sh(w, "git", "merge", "-q", "--no-edit", "a")
    assert rg.decide(rg.plan(w))[0] == "clear"


def test_subdirectory_unicode_names_and_a_repo_without_remotes():
    w = TMP / "local"
    sh(TMP, "git", "init", "-q", "local")
    for k, v in (("user.name", "t"), ("user.email", "t@t")):
        sh(w, "git", "config", k, v)
    commit(w, ".review-gate.toml", 'skip = ["*/vendor/*"]\n')
    commit(w, "vendor/é.py", code(100))
    commit(w, "src/é.py", code(40))
    p = rg.plan(w / "src")
    assert sorted(p["code"]) == [".review-gate.toml", "src/é.py"] and p["range"].startswith(
        sh(w, "git", "hash-object", "-t", "tree", "/dev/null")), p
    assert sh(w, "git", "diff", "--stat", p["range"])


def test_a_moved_file_counts_only_its_edits():
    w = repo("moves")
    commit(w, "old dir/app.py", code(100))
    rg.mark(w)
    sh(w, "git", "mv", "old dir", "new dir")
    (w / "new dir/app.py").write_text(code(100) + "extra = 1\n")
    sh(w, "git", "commit", "-qam", "move")
    p = rg.plan(w)
    assert p["code"] == {"new dir/app.py": 1}, p


def test_gitattributes_generated_files_are_not_reviewed():
    w = repo("attrs")
    commit(w, ".gitattributes", "schema/*.cs linguist-generated\n")
    commit(w, "schema/Types.cs", code(100))
    assert rg.decide(rg.plan(w))[0] == "skip"


def test_repo_config_extends_the_defaults():
    w = repo("config")
    commit(w, ".review-gate.toml", 'min_lines = 10\nsensitive = ["*/core/*"]\n')
    commit(w, "core/x.py", code(3))
    kind, msg = rg.decide(rg.plan(w))
    assert kind == "note" and "core/x.py" in msg and ".review-gate.toml" in msg, (kind, msg)


def test_an_unusable_config_keeps_the_defaults_and_says_so():
    w = repo("badcfg")
    commit(w, ".review-gate.toml", 'min_lines = "10"\nskip = "*.py"\n')
    commit(w, "app.py", code(40))
    p = rg.plan(w)
    assert p["min_lines"] == 30 and "min_lines, skip" in p["warning"], p
    commit(w, ".review-gate.toml", "min_lines = [\n")
    out = hook(w, "git push")
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "unreadable" in context(w, "REVIEW_GATE=skip git push")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            t = time.time()
            fn()
            print(f"ok {name} ({time.time() - t:.1f}s)")
