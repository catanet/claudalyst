# S1: hook invocation (owner-run)

Proves that the three hooks in `hooks/hooks.json` start through `hooks/launch.sh` in a live session, run silently and never show an error.

## Setup

1. Pick a scratch folder and export it: `export CLAUDALYST_HOME=<scratch folder>`.
2. From a different folder, start a session with this repository as the plugin: `claude --plugin-dir <this repository>`.

## Steps

1. Start the session. Note any hook error shown at startup.
2. Run `/hooks`. Expect three Claudalyst hooks listed: SessionStart, PreCompact, SessionEnd.
3. Send a short message, then run `/compact`. Note any hook error.
4. Exit the session. Note any hook error.

## Expected

- Three Claudalyst hooks are listed by `/hooks`.
- No hook error is shown at any point.
- Nothing from the hooks is printed except, at most, session-start context.
- After `/compact` and after exit, a job file under `$CLAUDALYST_HOME/jobs/pending/` or a `job-enqueued` line in `$CLAUDALYST_HOME/logs/claudalyst.log` exists. Without one, the spike fails.

## Result

Result: ______ (pass / fail, date, platform, notes)

## Later phases

- Windows with Git Bash.
- Windows PowerShell 5.1.
- Windows PowerShell 7.
