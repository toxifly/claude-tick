#!/usr/bin/env python3
"""review-gate: hold Claude's `git push` until the code added since the last review is reviewed.

  review-gate hook   PreToolUse hook for Bash (reads the hook JSON on stdin)
  review-gate plan   what a push from this repo needs now, and why
  review-gate mark   record HEAD as reviewed (run after the fixes are committed)

A review is recorded as the commit-message trailer `Review-gate: reviewed`, so it travels
with the branch across clones, machines and rebases. New code = non-merge commits reachable
from HEAD but not from the newest reviewed commit, nor from a remote branch other than this
branch's own upstream (those went through their own flow). With no reviewed commit yet,
everything already pushed is the baseline. Files marked `linguist-generated` or
`linguist-documentation` in .gitattributes are never reviewed.

Per-repo overrides: `.review-gate.toml` at the repo root (min_lines, skip, sensitive; the
lists add to the defaults). Globs match the path with a leading "/", and `*` crosses
directories, e.g. "*/crates/ffi*".
"""
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

DEFAULTS = {
    "min_lines": 30,
    "skip": ["*.md", "*.rst", "*/docs/*", "*/LICENSE*", "*.png", "*.jpg", "*.jpeg", "*.gif",
             "*.svg", "*.webp", "*.ico", "*.lock", "*/package-lock.json", "*/generated/*"],
    "sensitive": ["*/.github/*", "*/deploy/*", "*.sh", "*Dockerfile*", "*migration*", "*auth*",
                  "*secret*", "*security*", "*crypt*", "*/.claude/*", "*.service", "*hook*",
                  "*permission*", "*/.review-gate.toml"],
}
TRAILER = "Review-gate: reviewed"
BYPASS = "REVIEW_GATE=skip"
SEPARATORS = {";", "&", "&&", "|", "||", "(", ")", "\n"}
WRAPPERS = {"env", "time", "nohup", "command", "exec", "sudo"}
SHELLS = {"bash", "sh", "zsh", "dash"}
GIT_ARG_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")


def git(repo, *args, check=True, stdin=None):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, input=stdin)
    if check and p.returncode:
        raise RuntimeError(p.stderr.strip() or f"git {' '.join(args)} failed")
    return p.stdout.strip() if p.returncode == 0 else None


def config(repo):
    cfg = dict(DEFAULTS)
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


def marked_by_attributes(repo, paths):
    out = git(repo, "check-attr", "-z", "--stdin", "linguist-generated", "linguist-documentation",
              stdin="\0".join(paths) + "\0").split("\0")
    return {out[i] for i in range(0, len(out) - 2, 3) if out[i + 2] in ("set", "true")}


def plan(repo):
    """Commits and per-file changed lines (summed over commits) the next push would carry
    unreviewed."""
    upstream = git(repo, "rev-parse", "--abbrev-ref", "@{upstream}", check=False)
    others = ([f"--exclude={upstream}"] if upstream else []) + ["--exclude=*/HEAD", "--remotes"]
    done = git(repo, "log", "-1", "--format=%H", f"--grep=^{TRAILER}$", "HEAD", "--not", *others)
    revs = ["HEAD", "--not", done, *others] if done else \
        ["HEAD", "--not", "--exclude=*/HEAD", "--remotes"]
    commits, lines = [], {}
    for row in git(repo, "log", "--no-merges", "--topo-order", "--numstat", "--format=%x00%H %P",
                   *revs).splitlines():
        if row.startswith("\0"):
            commits.append(row[1:].split())
        elif row:
            added, deleted, path = row.split("\t", 2)
            lines[path] = lines.get(path, 0) + sum(int(n) for n in (added, deleted) if n.isdigit())
    cfg = config(repo)
    code = {p: n for p, n in lines.items() if n and not matches(p, cfg["skip"])}
    for p in marked_by_attributes(repo, list(code)) if code else ():
        del code[p]
    base = commits[-1][1] if commits and len(commits[-1]) > 1 else None
    return {"commits": commits, "code": code, "lines": sum(code.values()),
            "sensitive": sorted(p for p in code if matches(p, cfg["sensitive"])),
            "min_lines": cfg["min_lines"], "range": f"{base[:12]}..HEAD" if base else "HEAD",
            "since": "the last review" if done else "what is already pushed"}


def decide(p, bypass=False):
    """('clear' | 'skip' | 'note' | 'review', message)."""
    n, k = p["lines"], len(p["commits"])
    if not k:
        return "clear", ""
    if not n:
        return "skip", ""
    if bypass:
        return "note", (f"review-gate: pushed without review on request: {n} changed code lines "
                        f"in {k} commits since {p['since']}.")
    if n < p["min_lines"]:
        if not p["sensitive"]:
            return "skip", ""
        return "note", (f"review-gate: review skipped ({n} changed code lines, under "
                        f"{p['min_lines']}), but they touch {', '.join(p['sensitive'][:5])}. "
                        f"Ask Claude for a review if the change is risky.")
    return "review", (f"review-gate: this push carries {n} changed code lines in {k} commits "
                      f"since {p['since']} ({p['range']}), unreviewed. Run the review-gate skill, "
                      f"then push again. If the user asked to push without review, prefix the "
                      f"push command with {BYPASS}.")


def pushes(command, cwd):
    """(directory, bypass) for each `git push` in a shell command, following `cd`, `git -C`
    and `bash -c` scripts. Quoted text is data: `echo "git push"` is not a push."""
    lex = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
    lex.whitespace, lex.whitespace_split = " \t\r", True
    try:
        tokens = list(lex)
    except ValueError:
        return []
    found, where, words = [], Path(cwd), []
    for tok in tokens + [";"]:
        if tok not in SEPARATORS:
            words.append(tok)
            continue
        env = []
        while words and (ASSIGNMENT.match(words[0]) or words[0] in WRAPPERS):
            env.append(words.pop(0))
        cmd, args, words = (os.path.basename(words[0]), words[1:], []) if words else ("", [], [])
        if cmd == "cd":
            where = where / os.path.expanduser(args[0]) if args else Path.home()
        elif cmd in SHELLS and "-c" in args[:-1]:
            found += pushes(args[args.index("-c") + 1], where)
        elif cmd == "git":
            repo, i = where, 0
            while i < len(args) and args[i].startswith("-"):
                if args[i] == "-C" and i + 1 < len(args):
                    repo = repo / os.path.expanduser(args[i + 1])
                i += 2 if args[i] in GIT_ARG_OPTS else 1
            if args[i:i + 1] == ["push"]:
                found.append((repo, BYPASS in env))
    return found


def hook():
    """Deny an unreviewed push (the reason goes to Claude); show notes to the user."""
    data = json.load(sys.stdin)
    command = data.get("tool_input", {}).get("command", "")
    if "push" not in command:
        return
    notes = []
    for repo, bypass in pushes(command, data.get("cwd") or os.getcwd()):
        try:
            kind, msg = decide(plan(repo), bypass)
        except RuntimeError:
            continue  # not a repo, or git failed: never block on the gate's own failure
        if kind == "review":
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                     "permissionDecision": "deny",
                                                     "permissionDecisionReason": msg}}))
            return
        if kind == "note":
            notes.append(msg)
    if notes:
        print(json.dumps({"systemMessage": " ".join(notes)}))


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
    if git(repo, "log", "-1", "--format=%(trailers:key=Review-gate,valueonly)") == "reviewed":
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
    if cmd == "hook":
        hook()
        return
    if cmd not in ("plan", "mark"):
        sys.exit(__doc__)
    try:
        {"plan": show, "mark": mark}[cmd](Path.cwd())
    except RuntimeError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
