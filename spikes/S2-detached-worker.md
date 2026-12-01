# S2: detached worker (owner-run)

Proves that a background worker started from a hook keeps running after the hook returns and after the Claude Code session process has exited, in both interactive and print mode.

It relies on the `worker-finished` log line the worker writes when it exits.

## Setup

1. Pick a scratch folder and export it: `export CLAUDALYST_HOME=<scratch folder>`.
2. Work from a different folder, with a short synthetic task to talk about.

## Steps

1. Interactive: start a session with this repository as the plugin (`claude --plugin-dir <this repository>`). Give the worker real model time that outlasts the session: use turns that contain a clear correction (a segment the gate will not skip), or run `capture` and `backfill` over several sessions so several jobs are queued before you exit. Exit, and note the time the session process exited.
2. Print mode: run one print-mode session (`claude -p` with a prompt that contains a clear correction, and `--plugin-dir <this repository>`) and note the time it returned.
3. After each, wait for the worker to finish, then read `$CLAUDALYST_HOME/logs/claudalyst.log`.

## Expected

- A `worker-finished` line is logged for each run.
- The worker-finished line that follows the exit has a `jobs` field of at least 1 (the worker did real work, rather than finding an empty queue at once; the log has no start line, so `jobs` is the field that ties the line to the queued work) and a `ts` later than the time the session process exited, in both cases. A worker that finishes before the exit proves nothing; repeat with more queued work.
- The hook returned within its time budget and printed nothing but session-start context.
- No orphaned worker is left running once `worker-finished` appears.

## Result

Result: ______ (pass / fail, date, platform, notes)

## Later phases

- Windows job objects: the job may refuse `CREATE_BREAKAWAY_FROM_JOB`; verify the fallback without it keeps the worker alive after the session closes.
- Windows with Git Bash, PowerShell 5.1 and PowerShell 7.
