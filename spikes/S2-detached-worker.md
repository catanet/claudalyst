# S2: detached worker (owner-run)

Proves that a background worker started from a hook keeps running after the hook returns and after the Claude Code session process has exited, in both interactive and print mode.

It relies on the `worker-finished` log line the worker writes when it exits.

## Setup

1. Before each mode and each retry, pick a new, empty scratch folder and export it: `export CLAUDALYST_HOME=<new scratch folder>`. A worker of another run that finishes later would otherwise write its `worker-finished` line into the same log.
2. Work from a different folder, with a short synthetic task to talk about.

## Steps

1. Interactive: start a session with this repository as the plugin (`claude --plugin-dir <this repository>`). Give the worker real model time that outlasts the session, with ranges the gate will not skip: the gate counts typed turns, not corrections, so under the default `min_user_turns` of 3 a range with fewer is skipped as `too-small` unless it holds a tool error or a skill load. Type at least three turns before each capture point, or run `capture` and `backfill` over several such sessions so several jobs are queued before you exit. Exit, and note the time the session process exited.
2. Print mode: run print-mode sessions (the `-p` flag, with `--plugin-dir <this repository>`) that the gate will not skip. A single prompt yields one human turn, so under the default `min_user_turns` of 3 it is skipped as `too-small` unless the segment holds an error or a skill load. Make each print-mode run hit a tool error or load a skill within that run; resuming the session does not help, because each run's exit queues its own range and the gate counts one range's turns. Note the time the last one returned.
3. After each, wait for the worker to finish, then read `$CLAUDALYST_HOME/logs/claudalyst.log`.

## Expected

- A `worker-finished` line is logged for each run.
- The worker-finished line that follows the exit has a `jobs` field of at least 1 (the worker did real work, rather than finding an empty queue at once; the log has no start line, so `jobs` is the field that ties the line to the queued work) and a `ts` later than the time the session process exited, in both cases. A worker that finishes before the exit proves nothing; repeat with more queued work. A skipped job is counted in `jobs` too, so `jobs` alone does not show model work.
- For each run, interactive and print mode, the log has a `segment-finished` line whose `job` field equals the `job` of a `job-enqueued` line of that run (the hook writes it when it queues the run's range), and its `ts` is later than the time the session process exited. `jobs` of at least 1 and the absence of `segment-skipped` are not proof of model work: a `job-skipped` event for the job can come before any segment is read. A `job-skipped` line for that job, or a `segment-skipped` line (for example reason `too-small`), means the gate skipped it and the run proves nothing; redo it with a segment that passes the gate.
- The hook returned within its time budget and printed nothing but session-start context.
- No orphaned worker is left running once `worker-finished` appears.

## Result

Result: ______ (pass / fail, date, platform, notes)

## Later phases

- Windows job objects: the job may refuse `CREATE_BREAKAWAY_FROM_JOB`; verify the fallback without it keeps the worker alive after the session closes.
- Windows with Git Bash, PowerShell 5.1 and PowerShell 7.
