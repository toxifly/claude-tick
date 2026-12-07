#!/usr/bin/env python3
"""review-gate: hold Claude's `git push` until the code added since the last review is reviewed.

  review-gate hook   PreToolUse hook for Bash (reads the hook JSON on stdin)
  review-gate plan   what a push from this repo needs now, and why
  review-gate mark   record HEAD as reviewed (run after the fixes are committed)

A review is recorded as the commit-message trailer `Review-gate: reviewed`, so it travels
with the branch across clones, machines and rebases. New code = non-merge commits reachable
from HEAD but not from the newest reviewed commit, nor from a remote branch other than this
branch's own upstream (those went through their own flow). With no reviewed commit yet,
everything already pushed is the baseline. Scripts run from a file (`./ship.sh`) are not
read, so a push inside one passes unchecked. Files marked `linguist-generated` or
`linguist-documentation` in .gitattributes are never reviewed.

Per-repo overrides: `.review-gate.toml` at the repo root (min_lines, skip, sensitive; the
lists add to the defaults). Globs match the path with a leading "/", and `*` crosses
directories, e.g. "*/crates/ffi*".
"""
import contextlib
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

try:
    import tomllib
except ImportError:  # Python < 3.11: the defaults still apply
    tomllib = None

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
NOTES = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "review-gate"
SEPARATOR_CHARS = set(";&|()\n")
# wrapper -> its options that take a value
WRAPPERS = {"env": {"-u", "-C", "-S", "--unset", "--chdir"}, "time": {"-f", "-o"},
            "nohup": set(), "command": set(), "exec": {"-a"}, "nice": {"-n"},
            "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t", "-U", "--chdir"},
            "timeout": {"-s", "-k", "--signal", "--kill-after"}, "stdbuf": {"-i", "-o", "-e"},
            "ionice": {"-c", "-n", "-p"}, "xargs": {"-a", "-d", "-E", "-I", "-L", "-n", "-P", "-s"}}
CHDIR_OPTS = {"env": {"-C", "--chdir"}, "sudo": {"-D", "--chdir"}}
SHELLS = {"bash", "sh", "zsh", "dash"}
KEYWORDS = {"if", "then", "else", "elif", "while", "until", "do", "!", "{"}
SHELL_SCRIPT_OPT = re.compile(r"-[A-Za-z]*c[A-Za-z]*")
GIT_ARG_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
VAR = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
HEREDOC = re.compile(r"(?<!<)<<(-?)[ \t]*(['\"]?)([A-Za-z_][\w.-]*)\2")


def git(repo, *args, check=True, stdin=None):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, input=stdin,
                       encoding="utf-8", errors="surrogateescape")
    if check and p.returncode:
        raise RuntimeError(p.stderr.strip() or f"git {' '.join(args)} failed")
    return p.stdout.strip() if p.returncode == 0 else None


def config(repo):
    """(settings, warning): a file that can't be used leaves the defaults on, with a warning."""
    cfg, path = dict(DEFAULTS), Path(repo) / ".review-gate.toml"
    if not path.exists():
        return cfg, None
    if tomllib is None:
        return cfg, f"{path.name} needs Python 3.11+ to be read; using the defaults"
    try:
        local = tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        return cfg, f"{path.name} is unreadable ({e}); using the defaults"
    bad = [k for k, v in local.items() if not valid_setting(k, v)]
    if bad:
        return cfg, f"{path.name} has invalid {', '.join(bad)}; using the defaults"
    for k, v in local.items():
        cfg[k] = cfg[k] + v if isinstance(v, list) else v
    return cfg, None


def valid_setting(key, value):
    if key == "min_lines":
        return type(value) is int and value >= 0
    return key in ("skip", "sensitive") and isinstance(value, list) and \
        all(isinstance(g, str) for g in value)


def matches(path, globs):
    return any(fnmatch.fnmatch("/" + path, g) for g in globs)


def marked_by_attributes(repo, paths):
    out = git(repo, "check-attr", "-z", "--stdin", "linguist-generated", "linguist-documentation",
              stdin="\0".join(paths) + "\0").split("\0")
    return {out[i] for i in range(0, len(out) - 2, 3) if out[i + 2] in ("set", "true")}


def plan(repo):
    """Commits and per-file changed lines (summed over commits) the next push would carry
    unreviewed."""
    repo = git(repo, "rev-parse", "--show-toplevel")
    upstream = git(repo, "rev-parse", "--abbrev-ref", "@{upstream}", check=False)
    others = ([f"--exclude={upstream}"] if upstream else []) + ["--exclude=*/HEAD", "--remotes"]
    reviewed = git(repo, "log", "--format=%H", f"--grep=^{TRAILER}$", "HEAD", "--not",
                   *others).split()
    revs = ["HEAD", "--not", *reviewed, *others] if reviewed else \
        ["HEAD", "--not", "--exclude=*/HEAD", "--remotes"]
    commits, lines = changes(repo, revs)
    cfg, warning = config(repo)
    code = {p: n for p, n in lines.items() if n and not matches(p, cfg["skip"])}
    for p in marked_by_attributes(repo, list(code)) if code else ():
        del code[p]
    return {"commits": commits, "code": code, "lines": sum(code.values()),
            "sensitive": sorted(p for p in code if matches(p, cfg["sensitive"])),
            "min_lines": cfg["min_lines"], "range": review_range(repo, commits),
            "since": "the last review" if reviewed else "what is already pushed",
            "warning": warning}


def changes(repo, revs):
    commits, lines = [], {}
    out = git(repo, "log", "-z", "--no-merges", "--topo-order", "--numstat", "-M",
              "--format=%x01%H %P", *revs)
    for chunk in out.split("\x01")[1:]:
        head, _, stats = chunk.partition("\0")
        commits.append(head.split())
        fields = (e.lstrip("\n") for e in stats.split("\0"))
        for entry in filter(None, fields):
            added, deleted, path = entry.split("\t", 2)
            if not path:  # a moved file: its old and new paths follow, and only edits count
                next(fields, None)
                path = next(fields, "")
            lines[path] = lines.get(path, 0) + sum(int(n) for n in (added, deleted) if n.isdigit())
    return commits, lines


def review_range(repo, commits):
    """`<base>..HEAD`, from the oldest unreviewed commit's parent, or the empty tree when
    the history starts there."""
    if not commits:
        return "HEAD"
    if len(commits[-1]) > 1:
        return f"{commits[-1][1][:12]}..HEAD"
    return f"{git(repo, 'hash-object', '-t', 'tree', '/dev/null')}..HEAD"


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
                        f"A review can still be asked for if the change is risky.")
    return "review", (f"review-gate: this push carries {n} changed code lines in {k} commits "
                      f"since {p['since']} ({p['range']}), unreviewed. Run the review-gate skill, "
                      f"then push again. If the user asked to push without review, prefix the "
                      f"push command with {BYPASS}.")


def pushes(command, cwd, shell_vars=None):
    """(directory, bypass) for each `git push` in a shell command, following `cd`, `git -C`,
    wrappers (`sudo`, `timeout`, …), variables, and scripts passed by `bash -c` or heredoc.
    Quoted text is data: `echo "git push"` is not a push. A directory that can't be resolved
    (`cd $(…)`) leaves the current one; a `cd` inside `( … )` ends with it."""
    lex = shlex.shlex(inline_heredocs(command.replace("\\\n", " ")), posix=True,
                      punctuation_chars="();<>|&\n")
    lex.whitespace, lex.whitespace_split = " \t\r", True
    try:
        tokens = list(lex)
    except ValueError:
        return []
    found, where, svars, words, subshells = [], Path(cwd), dict(shell_vars or {}), [], []

    def moved(path):
        s = VAR.sub(lambda m: svars.get(m[1] or m[2], os.environ.get(m[1] or m[2], m[0])), path)
        return where if "$" in s or "`" in s else where / os.path.expanduser(s)

    for tok in tokens + [";"]:
        if not set(tok) <= SEPARATOR_CHARS:
            words.append(tok)
            continue
        assigned, words, chdir = unwrap(words)
        where = moved(chdir) if chdir else where
        cmd, args, words = (os.path.basename(words[0]), words[1:], []) if words else ("", [], [])
        if cmd in ("", "export"):
            svars.update(a.split("=", 1) for a in assigned + args if ASSIGNMENT.match(a))
        elif cmd == "cd":
            where = moved(args[0]) if args else Path.home()
        elif cmd in SHELLS:
            i = next((i for i, a in enumerate(args[:-1]) if SHELL_SCRIPT_OPT.fullmatch(a)), None)
            if i is not None:
                found += pushes(args[i + 1], where, svars | dict(a.split("=", 1) for a in assigned))
        elif cmd == "git":
            repo, i = where, 0
            while i < len(args) and args[i].startswith("-"):
                if args[i] == "-C" and i + 1 < len(args):
                    repo = moved(args[i + 1])
                i += 2 if args[i] in GIT_ARG_OPTS else 1
            if args[i:i + 1] == ["push"]:
                found.append((repo, BYPASS in assigned or svars.get("REVIEW_GATE") == "skip"))
        for ch in tok:
            if ch == "(":
                subshells.append((where, dict(svars)))
            elif ch == ")" and subshells:
                where, svars = subshells.pop()
    return found


def unwrap(words):
    """(assignments, the wrapped command's words, directory a wrapper changes to)."""
    assigned, chdir = [], None
    while words:
        if ASSIGNMENT.match(words[0]):
            assigned.append(words.pop(0))
            continue
        if words[0] in KEYWORDS:
            words.pop(0)
            continue
        name = os.path.basename(words[0])
        if name not in WRAPPERS:
            break
        words.pop(0)
        while words and words[0].startswith("-") and words[0] != "-":
            opt = words.pop(0)
            if opt == "--":
                break
            if opt in WRAPPERS[name] and words:
                value = words.pop(0)
                chdir = value if opt in CHDIR_OPTS.get(name, ()) else chdir
        if name == "timeout" and words:
            words.pop(0)
    return assigned, words, chdir


def inline_heredocs(command):
    """Turn each heredoc into a `-c '<body>'` argument: a shell reading one runs it as a
    script, any other command ignores it, and its text is never read as commands here."""
    lines, out, i = command.split("\n"), [], 0
    while i < len(lines):
        line, bodies = lines[i], []
        i += 1
        for m in HEREDOC.finditer(line):
            body = []
            while i < len(lines) and (lines[i].lstrip("\t") if m[1] else lines[i]) != m[3]:
                body.append(lines[i])
                i += 1
            i += 1
            bodies.append("-c " + shlex.quote("\n".join(body)))
        out.append(HEREDOC.sub(lambda _, it=iter(bodies): next(it), line))
    return "\n".join(out)


def hook():
    """PreToolUse: deny an unreviewed push (the reason goes to Claude), or save its notes.
    PostToolUse: give the saved notes to Claude to tell the user, so a push that fails says
    nothing (PreToolUse context reaches Claude only with an allow, which would skip the
    permission check). The gate's own failures never block a command."""
    try:
        data = json.load(sys.stdin)
        event, key = data.get("hook_event_name"), str(data.get("tool_use_id") or "")
    except Exception as e:
        print(json.dumps({"systemMessage": f"review-gate failed, push not checked: {e!r}"}))
        return
    saved = NOTES / f"{key}.txt" if re.fullmatch(r"[\w-]+", key) else None
    if event == "PostToolUse":
        if saved and saved.exists():
            print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext":
                  f"Pass this on to the user in your reply: {saved.read_text()}"}}))
            saved.unlink()
        return
    deny, notes = check(data)
    if deny:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                 "permissionDecision": "deny",
                                                 "permissionDecisionReason": deny}}))
    elif notes and not (saved and save_note(saved, " ".join(notes))):
        print(json.dumps({"systemMessage": " ".join(notes)}))


def save_note(path, text):
    """Keep a note for the PostToolUse hook; False if it can't be kept."""
    try:
        NOTES.mkdir(parents=True, exist_ok=True)
        for old in NOTES.glob("*.txt"):
            with contextlib.suppress(FileNotFoundError):  # another session's hook took it
                if time.time() - old.stat().st_mtime > 86400:  # its push failed
                    old.unlink()
        path.write_text(text)
        return True
    except OSError:
        return False


def check(data):
    """(deny reason or None, notes) for the pushes in a Bash command."""
    try:
        command = data.get("tool_input", {}).get("command", "")
        found = pushes(command, data.get("cwd") or os.getcwd()) if "push" in command else []
    except Exception as e:
        return None, [f"review-gate failed, push not checked: {e!r}."]
    notes = []
    for repo, bypass in dict.fromkeys(found):
        try:
            p = plan(repo)
        except RuntimeError:
            continue  # not a repo
        except Exception as e:
            notes.append(f"review-gate failed in {repo}, push not checked: {e!r}.")
            continue
        if p["warning"]:
            notes.append(f"review-gate: {p['warning']}.")
        kind, msg = decide(p, bypass)
        if kind == "review":
            return msg, notes
        if kind == "note":
            notes.append(msg)
    return None, notes


def show(repo):
    p = plan(repo)
    kind, msg = decide(p)
    print(f"since {p['since']}: {len(p['commits'])} commits, {p['lines']} changed code lines "
          f"(threshold {p['min_lines']}) -> {kind}")
    for path, n in sorted(p["code"].items(), key=lambda x: -x[1]):
        print(f"  {n:6d}  {path}{'  [sensitive]' if path in p['sensitive'] else ''}")
    if p["commits"]:
        print(f"range: {p['range']}")
    if p["warning"]:
        print(f"warning: {p['warning']}")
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
