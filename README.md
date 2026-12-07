# claude-tick

Event-driven check-ins for long-running Claude Code sessions. One background
command polls jobs with a small stdlib Python probe, locally or over ssh (no
tokens), and wakes the session with a single line: `NOTHING …` on the keep-warm timer, `DUE …` when a job finished,
failed, crashed, went silent, left a GPU idle, ran past its ETA, or a planned
event came up. The session-side routine lives in `skill/tick/SKILL.md`.

## Install (each machine)

    git clone git@github.com:toxifly/claude-tick.git ~/projects/claude-tick
    ~/projects/claude-tick/install.sh      # ~/.local/bin/tick + ~/.claude/skills/tick

Updates are pulled once a day by a cron entry `install.sh` adds; the links follow. Needs Python 3.11+ (tomllib) here,
`python3` on watched hosts, and `ssh` aliases with `BatchMode` access for them.

## Keep warm or sleep

`claude_tick/cost.py` compares, in base-input-token units (1-hour cache write
2x, output 5x, cache read 0.05x on Opus 5.5 / Sonnet 5.5, 0.025x on Fable and
Mythos 5.x):

- keep warm: `(wakes before the next expected event) x (read x context + quiet wake)`
- let it go: above the idle-compaction threshold, `read x context + 5 x summary +
  2 x post-compaction context`; below it, `2 x context` for a cold rewrite.

Post-compaction context depends on size: measured medians of 43k below 150k,
48k at 150-200k and ~80k above (the session's own history is used above 200k);
the summary is ~7k output tokens. The quiet-wake cost defaults to 7k (`quiet_wake_tokens`). At ~225k context on Opus
5.5 keeping warm wins below about 9 hours of quiet; on Fable 5.2, about 13.

## review-gate

A second tool in this repo: a `PreToolUse` hook that holds Claude's `git push` until the
code added since the last review has been through `/simplify` and `/code-review --fix`
(skill `skill/review-gate/SKILL.md`). Docs, generated files and small changes pass; small
changes to sensitive files (deploy, CI, auth, hooks, …) pass with a note that a
`PostToolUse` hook hands to Claude to tell the user. A review is recorded as the commit-message trailer `Review-gate: reviewed`, so
it travels with the branch. `install.sh` registers the hook in `~/.claude/settings.json`;
per-repo tuning goes in `.review-gate.toml` (see the docstring of `review_gate.py`).
It reads the command Claude runs (through `cd`, wrappers, `bash -c` and heredocs) but not
script files, so a push from inside `./ship.sh` passes unchecked.

## Test

    python3 tests/test_tick.py
    python3 tests/test_review_gate.py
