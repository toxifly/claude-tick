---
name: tick
description: Wait on long-running work (training, evaluations, builds, other machines, other sessions' reports) without polling by hand. A background tick polls for free and wakes this session with one line only when something finished, failed, crashed, went idle, is overdue, or the prompt cache needs keeping warm. Use whenever you would otherwise schedule check-ins, run /loop or ScheduleWakeup for monitoring, or "check back in N minutes" on running jobs.
---

# tick: event-driven check-ins

`tick` (`~/.local/bin/tick`, repo `~/projects/claude-tick`) is a background waiter for this session. It polls jobs with shell commands (no tokens) and exits with one line, which wakes you:

- `NOTHING …` the keep-warm timer ran out and nothing happened. The line carries a short status.
- `DUE …` something needs you:
  - a `done` or `fail` line, or error lines (tracebacks, OOM, CUDA errors, segfaults by default);
  - a tmux session or process gone before `done`;
  - a hang: no output past the job's learned limit (the line says whether its CPU/GPU is still busy, "hung?", or idle), or no new `progress` line past `progress_min` while the log keeps growing;
  - a job alive but idle (process tree near 0 CPU and GPU under 10%);
  - a GPU idle with no job busy on the CPU, or idle past `idle_max_min` even with one;
  - an `eta` overdue, a `[[due]]` time reached, new files in an inbox, or a host unreachable.

It also decides how long to sleep. If the next expected event is close, it wakes every 54 minutes to keep the 1-hour prompt cache warm. If the event is far away, it sleeps until then and lets Claude Code's idle compaction shrink the context first. The line ends with that decision and its numbers (`tick plan` prints them).

## Start

1. `tick init` prints this session's watch file path (state lives in `~/.local/state/claude-tick/<session>/`). Edit it: one `[[watch]]` per job, `[[gpu]]` per machine whose GPU must stay busy, `[[due]]` for expected events that aren't a log line. The file's comments document every field.
2. `tick check` probes once and prints everything, without consuming events. Use it to confirm the watch file before relying on it.
3. Start the tick with the Bash tool, `run_in_background: true`: `tick run`.

Don't also run `/loop` or `ScheduleWakeup` for the same jobs; stop them when switching to tick (`ScheduleWakeup` with `stop: true`).

## On every tick wake

In one message, run `tick last` (foreground) and `tick run` (background) together.

- **`NOTHING`**: reply with that line, verbatim, and nothing else. Read no files and run no other checks.
- **`DUE`**: do the full check on what the line names: `tick check`, the named logs, the run's own status tools. Then act within the authority the user gave you, update the watch file (new job, next stage's `done` marker and `eta`, finished jobs removed), and report the result in plain words.
  - A suspected hang or error lines: read the log tail and the process state (`py-spy dump`, `top -p`) before deciding. Decide whether the job needs stopping, restarting or changing, and whether the watch needs tuning (a phase that is legitimately silent or CPU-only). Don't just silence the alarm.

The tick only reports a condition once; it re-arms when the condition clears. `tick check` lists conditions that are still active.

## Keep it accurate

- The watch file is the state; keep it current rather than re-stating it in prompts. Long-lived notes belong in the project's own docs.
- Give every job an `eta` when you can estimate one. Without one the tick can't tell a quiet wait from a long one, and a late job is only noticed through `stall_min`.
- When nothing runs or is queued, don't restart the tick; say so in your report.
- After a user message, the tick keeps running. Restart it only if it is gone (no running background `tick run`).
