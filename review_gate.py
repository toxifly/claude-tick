#!/usr/bin/env python3
"""review-gate: hold Claude's `git push` until the code added since the last review is reviewed.

  review-gate hook   PreToolUse and PostToolUse hook for Bash (reads the hook JSON on stdin)
  review-gate plan   what a push from this repo needs now, and why
  review-gate mark   record HEAD as reviewed (run after the fixes are committed)

A review is recorded as the commit-message trailer `Review-gate: reviewed`, so it travels
with the branch across clones, machines and rebases. New code = non-merge commits reachable
from HEAD but not from the newest reviewed commit, nor from a remote branch other than this
branch's own upstream (those went through their own flow). With no reviewed commit yet,
everything already pushed is the baseline. Per-repo overrides:
`.review-gate.toml` at the repo root (min_lines, skip, sensitive; lists are added to
the defaults). Globs match the path with a leading "/", and `*` crosses directories.
"""
import fnmatch
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

DEFAULTS = {
    "min_lines": 30,
    "skip": ["*.md", "*.rst", "*.txt", "*/docs/*", "*/LICENSE*", "*.png", "*.jpg", "*.jpeg",
             "*.gif", "*.svg", "*.webp", "*.ico", "*.lock", "*/package-lock.json",
             "*/generated/*"],
    "sensitive": ["*/.github/*", "*/deploy/*", "*.sh", "*Dockerfile*", "*migration*", "*auth*",
                  "*secret*", "*security*", "*crypt*", "*/.claude/*", "*.service", "*hook*",
                  "*permission*", "*/.review-gate.toml"],
}
TRAILER = "Review-gate: reviewed"
PUSH = re.compile(r"(?:^|[;&|(]\s*|\s)git\s+(?:-C\s+([^\s;&|)]+)\s+)?push\b")
CD = re.compile(r"(?:^|[;&|(]\s*)cd\s+([^\s;&|)]+)")
QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
NOTES = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "review-gate-notes.json"
BYPASS = "REVIEW_GATE=skip"


def git(repo, *args, check=True):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and p.returncode:
        raise RuntimeError(p.stderr.strip() or f"git {' '.join(args)} failed")
    return p.stdout.strip() if p.returncode == 0 else None


def last_reviewed(repo):
    return git(repo, "log", "-1", "--format=%H", f"--grep=^{TRAILER}$", "HEAD") or None


def config(repo):
    cfg = {k: list(v) if isinstance(v, list) else v for k, v in DEFAULTS.items()}
    try:
        with open(Path(repo) / ".review-gate.toml", "rb") as f:
            local = tomllib.load(f)
    except OSError:
        return cfg
    for k, v in local.items():
        cfg[k] = cfg.get(k, []) + v if isinstance(v, list) else v
    return cfg


def matches(path, globs):
    return any(fnmatch.fnmatch("/" + path, g) for g in globs)


def plan(repo):
    """Commits and per-file changed lines that the next push would carry unreviewed."""
    done = [c for c in [last_reviewed(repo)] if c]
    upstream = git(repo, "rev-parse", "--symbolic-full-name", "@{upstream}", check=False)
    remotes = [r for r in git(repo, "for-each-ref", "--format=%(refname)", "refs/remotes").split()
               if not r.endswith("/HEAD") and (r != upstream or not done)]
    exclude = done + remotes
    revs = ["HEAD", "--not", *exclude] if exclude else ["HEAD"]
    commits = git(repo, "rev-list", "--no-merges", "--topo-order", *revs).split()
    lines = {}
    if commits:
        for row in git(repo, "log", "--no-merges", "--numstat", "--format=", *revs).splitlines():
            added, deleted, path = (row.split("\t", 2) + ["", ""])[:3]
            if path:
                n = (int(added) if added.isdigit() else 0) + (int(deleted) if deleted.isdigit() else 0)
                lines[path] = lines.get(path, 0) + n
    cfg = config(repo)
    code = {p: n for p, n in lines.items() if n and not matches(p, cfg["skip"])}
    oldest = commits[-1] if commits else None
    base = git(repo, "rev-parse", "--verify", "-q", f"{oldest}^", check=False) if oldest else None
    return {"commits": commits, "exclude": exclude, "code": code,
            "range": f"{base[:12]}..HEAD" if base else "HEAD",
            "sensitive": sorted(p for p in code if matches(p, cfg["sensitive"])),
            "lines": sum(code.values()), "min_lines": cfg["min_lines"],
            "since": "the last review" if done else "what is already pushed" if remotes
            else "the first commit"}


def decide(p, bypass=False):
    """('clear' | 'skip' | 'note' | 'review', message for Claude)."""
    n, k = p["lines"], len(p["commits"])
    if not k:
        return "clear", ""
    if not n:
        return "skip", ""
    if bypass:
        return "note", (f"review-gate: review skipped on request; {n} changed code lines in {k} "
                        f"commits since {p['since']} went out unreviewed. Tell the user.")
    if n < p["min_lines"]:
        if not p["sensitive"]:
            return "skip", ""
        return "note", (f"review-gate: review skipped ({n} changed code lines, under "
                        f"{p['min_lines']}), but they touch {', '.join(p['sensitive'][:5])}. "
                        f"Tell the user, and suggest the review-gate skill if the change is risky.")
    return "review", (f"review-gate: this push carries {n} changed code lines in {k} commits "
                      f"since {p['since']} ({p['range']}), unreviewed. Run the review-gate skill, then "
                      f"push again. If the user asked to push without review, prefix the push "
                      f"command with {BYPASS}.")


def push_repo(command, cwd):
    """The directory a `git push` in `command` runs in: `cwd`, then every `cd dir` before it,
    then its `-C dir`. Quoted text is ignored, so `echo "git push"` is not a push."""
    bare = QUOTED.sub("''", command)
    m = PUSH.search(bare)
    if not m:
        return None
    where = Path(cwd)
    for d in [c.group(1) for c in CD.finditer(bare[:m.start()])] + [m.group(1)]:
        if d and d != "''":
            where = where / os.path.expanduser(d)
    return where


def hook():
    """Pre: block an unreviewed push, or save a note for after it. Post: hand the note to
    Claude (PreToolUse context only reaches Claude with an allow, which would skip the
    usual permission check)."""
    data = json.load(sys.stdin)
    key, event = data.get("tool_use_id", ""), data.get("hook_event_name", "PreToolUse")
    try:
        notes = json.loads(NOTES.read_text())
    except (OSError, ValueError):
        notes = {}
    if event == "PostToolUse":
        if key in notes:
            msg = notes.pop(key)
            NOTES.write_text(json.dumps(notes))
            print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": msg}}))
        return
    command = data.get("tool_input", {}).get("command", "")
    repo = push_repo(command, data.get("cwd") or os.getcwd())
    if repo is None or git(repo, "rev-parse", "--git-dir", check=False) is None:
        return
    kind, msg = decide(plan(repo), BYPASS in command)
    if kind == "review":
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "deny",
                                                 "permissionDecisionReason": msg}}))
    elif kind == "note":
        NOTES.parent.mkdir(parents=True, exist_ok=True)
        NOTES.write_text(json.dumps({**dict(list(notes.items())[-20:]), key: msg}))


def show(repo):
    p = plan(repo)
    kind, msg = decide(p)
    print(f"since {p['since']}: {len(p['commits'])} commits, {p['lines']} changed code lines "
          f"(threshold {p['min_lines']}) -> {kind}")
    for path, n in sorted(p["code"].items(), key=lambda x: -x[1]):
        print(f"  {n:6d}  {path}{'  [sensitive]' if path in p['sensitive'] else ''}")
    if p["commits"]:
        print(f"range: {p['range']}")
    if msg:
        print(msg)


def mark(repo):
    """Add the trailer to HEAD if it is unpushed, else record it in an empty commit."""
    if git(repo, "status", "--porcelain", "--untracked-files=no"):
        sys.exit("uncommitted changes: commit the review fixes first")
    if TRAILER in git(repo, "log", "-1", "--format=%B", "HEAD").splitlines():
        print("HEAD is already marked reviewed")
        return
    pushed = git(repo, "branch", "-r", "--contains", "HEAD")
    if pushed:
        git(repo, "commit", "--allow-empty", "-q", "-m", "Review: no changes", "--trailer", TRAILER)
    else:
        git(repo, "commit", "--amend", "--no-edit", "-q", "--trailer", TRAILER)
    print(f"reviewed up to {git(repo, 'rev-parse', '--short=12', 'HEAD')}"
          f"{' (empty commit: HEAD was already pushed)' if pushed else ''}")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "plan"
    try:
        if cmd == "hook":
            hook()
        elif cmd in ("plan", "mark"):
            (show if cmd == "plan" else mark)(Path.cwd())
        else:
            sys.exit(__doc__)
    except RuntimeError as e:
        if cmd == "hook":
            return  # never block a push because the gate itself failed
        sys.exit(str(e))


if __name__ == "__main__":
    main()
