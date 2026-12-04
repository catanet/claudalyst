<p>
  <a id="top"></a>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/architecture-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/architecture-light.svg">
    <img src="assets/architecture-light.svg" alt="Claudalyst architecture: capture, learn and deliver, three steps joined by a red pulse" width="100%">
  </picture>
</p>

<p>
  <a href="README.md"><b>README</b></a> ·
  <a href="ARCHITECTURE.md"><b>Architecture</b></a> ·
  <a href="DEV.md"><b>Development</b></a> ·
  <a href="CONTRIBUTING.md"><b>Contributing</b></a> ·
  <a href="CODING_GUIDELINES.md"><b>Guidelines</b></a> ·
  <a href="SECURITY.md"><b>Security</b></a>
</p>

This is how Claudalyst turns a Claude Code session into a rule or a skill, and what keeps each step safe. The [README](README.md) covers installing and using it; [DEV.md](DEV.md) covers working on the code.

## Overview

```mermaid
flowchart LR
  subgraph session [Claude Code]
    direction TB
    start[Session start]
    capture["Compaction,<br/>session end"]
  end
  capture --> queue[(Job queue)]
  start -. catch up .-> queue
  queue --> worker["Worker<br/>one per account"]
  worker --> pipeline["Condense, gate,<br/>screen, write, validate"]
  pipeline --> store[(Store)]
  store --> start
  store --> folders[".claude/skills/learned-*"]
  store <--> app["claudalyst app<br/>and commands"]
  upkeep[Weekly upkeep] <--> store

  classDef step fill:#0B0B0B,stroke:#C1121F,stroke-width:2px,color:#F5F5F5
  classDef data fill:#C1121F,stroke:#C1121F,stroke-width:2px,color:#FFFFFF
  class start,capture,worker,pipeline,folders,app,upkeep step
  class queue,store data
  style session fill:none,stroke:#C1121F,stroke-width:1.5px,stroke-dasharray:4 3,color:#C1121F
  linkStyle default stroke:#C1121F,stroke-width:2px
```

Hooks capture work and deliver results; they never call a model. A detached worker does the learning. The store holds everything, and the terminal app and the commands read and change it.

## Capture

Claude Code runs three hooks (`hooks/launch.sh`, then `claudalyst/hook.py`):

- **Compaction and session end** queue the new part of the transcript as a job and start a detached worker.
- **Session start** brings the repository's learned skill folders up to date, prints the learned rules into the session's context, queues recent sessions that grew after they were queued, and starts the weekly upkeep when it is due.

Every hook works within a short budget and reads a bounded stretch of a transcript, except when it recovers from an unfinished last record or a transcript that shrank, which can scan back to the start of the file. It never calls a model and never blocks the session: when the store is busy, it skips its work and logs a reason code. It always exits 0 and prints nothing except the session-start context. `CLAUDALYST_DISABLE=1`, a paused repository and `exclude_globs` stop capture before anything is queued.

## The worker

A worker runs detached, claims the queued jobs of one account, and runs each through the pipeline. One worker runs per account, and at most `max_workers` (2) run at once across accounts. A worker holds its account with a lock file and an OS file lock on it, so a live worker is never taken for a stale one. Where OS file locks are missing or unsupported (Windows, or `flock` failing with `EOPNOTSUPP` or `ENOTSUP`), the lock file alone decides: one whose process is gone on this host is taken over at once, otherwise once it is old enough, so a worker that hangs without refreshing its lock can be taken over. Where file locks fail with any other error, as on a network share without its lock service, no worker runs: `status` and **Queue and runs** say so (`os-lock-failed`), and the store belongs on a local filesystem. An account lock file you cannot open is kept as held, as its holder may still hold its OS lock, so that account learns nothing until you repair the file: `status` and **Queue and runs** say so (`lock-denied`).

- **Pace.** Each account starts at most `hourly_job_budget` jobs per hour (60 by default, up to 120). A job that only checks whether a transcript shrank makes no model call and takes no place. A backfill is spread over as many hours as it needs, oldest session first.
- **Usage limits.** A job stopped by a usage limit, such as the 5-hour or the weekly limit, is never dropped and counts no attempt. The limit applies to the whole account: the worker stops, and no worker of that account takes a job until the reset time Claude Code reports. A wait the store cannot record holds the whole account the same way: the worker keeps the account's lock, and no other worker of the account runs a job, until the store records the wait or it is over: past its reset, and past the reset of any older wait it replaced. Once the wait is recorded, the refused job is made due behind it. The job's own mark (no attempt) is written before the worker lets the account go; only if the store still refuses it after about a week does the worker let go anyway, and that job may then be charged one attempt. During the wait, one call an hour may try whether the limit has lifted, when it cannot bill credits the `credits` setting rules out; a try that settles nothing still takes its hour, and one the plan plainly takes ends the wait (with `credits` at `pause`, only when its report says it was not billed). When it reports none, the wait lasts 15 minutes, 30 minutes, an hour or 2 hours, chosen by the refused job's earlier retries (2 hours at most), unless an allowed hourly try ends it sooner; nothing runs at those times by itself: the next worker a session hook or `run` starts makes the try. The account keeps the wait, with its reset and an hourly try, and the refused job stays due behind it. The try applies only when it cannot spend credits against the `credits` setting of the moment: the setting is `use`, or the refusing call itself said extra usage is refused. So a change of setting, or a run the person asks for, takes effect at once on a recorded wait. Neither releases a wait the store has not recorded: its worker keeps the account until the store takes the wait or it is over. A worker that stops at the limit records the wait and exits; it starts nothing. The account's queued work waits for the next session hook, whose worker honors the wait, takes the hourly try when one is allowed, and runs the queue once the wait is over; work queued during a long wait may sit until the person opens a session. That worker also takes up again a wait an earlier version recorded, which a worker could not finish taking over (a job it could not rewrite, or a record the store refused); its jobs keep the reset until then. Work held back by the hourly budget, by its own time, or in a claim not yet due for recovery waits for a session hook too, so a backfill does not run around the clock. A call the plan takes during the hourly try ends the wait. A run the person asks for (`run`, `retry`, **Run**) ends the wait it was shown, never a newer refusal, and a limit still in force sets it again.
- **Credits.** With `credits` at `pause`, the default, a call billed to extra usage keeps its answer, and the account pauses until the billed limit resets: the next model call is refused before it starts. A call counts as billed when an event says so, does not plainly say no (with `pause`, an event that leaves out whether it billed counts too) or cannot be read, or the call was answered although an event refused the plan. The pause lasts until the latest reset among those events' own limits, or 5 hours when one gives none; a reset already past starts none. The pause is its own record, synced to disk when it is written, held in memory too when the store cannot write it, and written again with its call's plan usage before the worker lets the account go. When the store still refuses it, the worker keeps the account's lock, outside the store hold so a purge is never blocked, and tries again until the pause is recorded or over, whatever the `credits` setting, so no other worker of the account can bill credits meanwhile; a purge that gives up does not end it, and a store made at its path since never receives it, as long as the worker gave the old store its id (a random name written when the worker starts, or before its next model call). A worker that could not write that id writes the pause into whichever store it finds, so replacing the store does not always clear the pause. That pause lives only in the worker's memory until it is recorded, so a worker that dies first, like one killed right after a billed call, loses it. Once the pause is recorded or over, the worker lets the account go and starts nothing: queued work waits for the next session hook, as after a usage limit. Only switching to `use` ends a recorded pause early; a run the person asks for does not, and neither ends a pause the worker still holds unrecorded. With `use`, learning goes on.
- **Transient failures.** A network or server failure is retried with backoff up to six times without using up the job's retries.
- **Other failures.** A job is retried after 15 minutes, then 30, and dropped after two retries. Later parts of a session wait while an earlier part is pending, or while a queue file that cannot be read may hold one the ledger does not cover yet; **Queue and runs** and `retry` name that unreadable file as the reason. The ledger never moves past an earlier part, even one a scan missed, and a capture or a resume that skips a stretch first records any part it published before it was interrupted, under its own id or a generated one, skipping nothing while a queue file that could hold that part cannot be read. A part the worker finished before its capture recorded it counts as queued, so the next part is queued after it under an id of its own. So the work of a session is applied in order, and a job that finished all its work is never run again.

Every run is recorded with its outcome, duration and reason code, which **Queue and runs** and `claudalyst queue` show.

## The learning pipeline

1. **Condense and scrub.** The transcript becomes a compact text in which each line says who wrote it: words you typed, pastes, tool output, Claude's replies. Secrets and home paths are removed before any model sees it.
2. **Gate.** A part with no turn you typed is skipped. So is a short one, with fewer than `min_user_turns` typed turns, no tool errors and no skill loads. Neither costs a model call.
3. **Screen.** A small model (`screen_model`, Sonnet at low effort) proposes at most five candidate lessons for the part.
4. **Write.** A stronger model (`write_model`, Opus at medium effort) writes each candidate as a rule or a skill, with a title and a description, or patches an existing item.
5. **Validate.** Code checks every answer: each quote against your typed lines, the schema, sizes and forms, secrets and home paths, your earlier removals, and a trigger test for each new skill. An answer that fails is dropped or sent back once for a rewrite, never repaired by guesswork.

Each model call runs `claude -p` through your own login, in print mode, with no tools, MCP tools disallowed and no saved session, taking at most a few turns. The worker marks its own runs, so its sessions are never learned from. Claude Code's message stream carries the account's plan usage with each call (`rate_limit_event`): the 5-hour and weekly use, when each resets, and whether the call was billed to extra usage. The worker keeps the latest per account, for the limits above and for **Queue and runs**; a window's share carries over only to a report that names the same reset. A call counts as taken by the plan only when its result plainly says it is not an error, and a clean exit with no usable answer whose output shows a limit is a usage limit, not an unreadable answer.

## Delivery

- **Rules** are printed at session start, within fixed budgets: `user_rule_budget` characters for rules about you and `repo_rule_budget` for the repository's rules (4,000 each).
- **Skills** are written to `.claude/skills/learned-*/` in the repository (the `prefix` setting), at most `max_skills_per_repo` (30) per repository. Unless `git_exclude` is `off`, Claudalyst adds `/.claude/skills/learned-*/` to the local `.git/info/exclude` so git does not show them. When a repository cannot be written to, the session start lists the skills as an index that points to the store's copies.
- **When.** Skill folders are brought up to date at each session start and after each background job, so a skill learned at a compaction is usable in the same session.
- **Workspaces.** A session in a folder outside Git (a `path` repository) that holds Git repositories in its subfolders, or one level below them, also gets each repository's own rules and skills (`workspace.py`), in a section per repository within `repo_rule_budget` each and the overall cap. Its skills are listed as an index of the store's copies; nothing is written into those repositories from the workspace. The search skips hidden folders, links, the home folder and the file system root, and asks git within a fixed time budget. Browse, the session-start notice and the New and Changed tags cover the same repositories, and a removal made there applies to the repository that holds the learning. A new lesson of any session is filed under the Git repository it worked in (`target.py`): the files edited in the exchanges around the lines it cites decide, else the working folders the records name, each resolved by git in the worker; mixed evidence, a folder outside Git or no evidence keeps it with the session's own repository. Each repository's lessons are written against that repository's own items, profile, pause, exclusions and removals, and applied under their own segment reference before the session's own (`pipeline._Segment._groups`). A lesson for a paused or excluded repository is dropped, never filed elsewhere. Browse can move an older workspace learning to one of its repositories.

### Your edits

You can edit a learned skill's folder directly. At the next sync, your edit is imported into the store. An edit to a skill that is also used in other repositories follows `shared_edits`: by default it becomes this repository's own copy, and the original stays unchanged elsewhere. While a repository is paused, edits wait and are imported when you resume.

With `edits_confirm` at `yes`, an imported edit confirms the skill, and deleting the line that says it is not yet confirmed confirms it. With `no`, that line comes back until you confirm the skill in review. With `propose`, the edit waits in review, saved in the private store, and the skill does not change until you accept it. Deleting a folder removes the skill from this repository. When every learned folder of a checkout is gone at once, as in a fresh clone, Claudalyst treats it as a wipe and writes them all again.

## Sharing between repositories

The learned items of every repository live in one store. A repository's item reaches another repository only after that repository's own sessions give evidence for it, and a session in one repository never changes another repository's items, except that a session files a new lesson under the repository its evidence worked in, and that a shared item's (rule or skill) origin repository can patch it, which changes the one stored item in every repository sharing it. A rule about you applies everywhere once you confirm it, or once a second repository shows the same lesson; `personal_rules` set to `immediate` applies it at once, unconfirmed. [SECURITY.md](SECURITY.md#out-of-scope) states exactly what the screen and write prompts carry across repositories.

## Upkeep

Every `upkeep_interval_days` (7), upkeep merges near-duplicates, archives unconfirmed skills nobody loads, and flags items that went stale (`rule_stale_days`, `confirmed_skill_stale_days`, `unconfirmed_skill_stale_days`).

## Accounts

An account is a Claude Code configuration folder: `~/.claude` is the `default` account, and any other folder is keyed by its absolute path. Every job carries the account it was captured under, and its model calls run with that folder's login.

- **In a session**, `CLAUDE_CONFIG_DIR` decides when it is set; otherwise the folder the transcript sits under decides. When Claude Code strips the hook's environment, the transcript's folder decides, and a session whose account cannot be told is skipped, never guessed.
- **From a terminal**, `claudalyst --dir NAME` or `CLAUDE_CONFIG_DIR` names the folder; without either, the default account.
- **A worker** refuses a job whose account differs from its own environment, so a job is never billed to another login.

Learnings are shared across accounts; the queue, the hourly budget, the plan usage and the usage-limit cooldown are per account.

## The store

There is one store per OS user, whatever the Claude Code configuration folder:

- **Linux and WSL:** `$XDG_DATA_HOME/claudalyst`, or `~/.local/share/claudalyst`.
- **macOS:** `~/Library/Application Support/claudalyst`.
- **Windows:** `%LOCALAPPDATA%\claudalyst`.

It holds `state.db` (SQLite), the item files, `config.json`, `logs/` and the job queue in `jobs/`. `CLAUDALYST_HOME` moves it, and `claudalyst status` prints its location. The folder is private to you (mode 0700, files 0600), and logs hold reason codes only, never transcript text.

## Safety guarantees

- **Only your typed words count as evidence.** A correction must quote words you typed in that session, and every lesson must cite a line you typed. A pasted block, a tool result, a file, an accepted prompt suggestion and Claude's replies never count as evidence: the condenser fences them, and the check compares quotes against your typed text in code. The wording of the lesson is the model's.
- **Scrubbed before any model sees it.** Secrets and home paths are removed before any model sees a transcript, and every item is scanned for them again before it is stored.
- **Model output is untrusted.** Every answer must match a strict schema. Sizes, forms and quotes are checked in code, and an answer that fails is dropped, never repaired by guesswork.
- **Model calls run without tools.** Each call runs `claude -p` in print mode with no tools, MCP tools disallowed and no saved session, taking at most a few turns so that an answer that does not match the schema can be corrected.
- **Repositories are written narrowly.** Claudalyst writes only `.claude/skills/<prefix>*/` (`learned-` by default), through directory descriptors that never follow a symbolic link. It removes only a folder whose `SKILL.md` carries the id it recorded, and only files it wrote. Folders you made yourself are never touched.
- **Git commands are read-only.** Claudalyst never commits and never edits `.gitignore`. Its one write to git metadata is the line `/.claude/skills/<prefix>*/` in the local `info/exclude`, which also hides a folder of your own with that prefix, appended once, refused when that file is a link, and skipped when `git_exclude` is `off`.
- **Your decisions hold.** A removed item stays removed in that repository, and no later patch or merge brings it back. A pause stops learning from sessions there; edits you make meanwhile wait until you resume.
- **Hooks stay out of your way.** They never call a model and never block your session. When the store is busy, they skip their work.
- **Concurrent use is safe.** Several sessions, accounts and workers can run at once. Jobs are claimed atomically, and each write to an item checks the revision it read.

> [!NOTE]
> Nothing leaves your machine except the model calls made through your own `claude` login. Claudalyst has no server, no telemetry and no network code of its own.

## Module map

| Area | Modules |
| --- | --- |
| Entry points | `hooks/launch.sh`, `hooks/run.py`, `claudalyst/hook.py`, `claudalyst/cli/` (a module per command group), `claudalyst/worker/` (the worker loop, its usage waits, the guard on each call) |
| Terminal app | `claudalyst/app/` (`ui.py`, `screens.py`, `display.py`, `data.py`, `launcher.py`), `cli_help.py`, `explain.py`, `polish.py` |
| Install and lifecycle | `install.sh`, `lifecycle.py`, `.github/workflows/release.yml` |
| Reading transcripts | `transcript.py` (parser), `condense.py` (condenser and quote form), `census.py`, `scrub.py` |
| Deciding what to learn | `gate.py`, `pipeline.py`, `prompts/`, `schemas.py`, `operations.py`, `validate.py`, `sharing.py`, `trigger.py` |
| Storing | `db.py`, `items.py`, `apply.py`, `knowledge.py`, `review.py`, `upkeep.py`, `upkeep_due.py` |
| Writing into repositories | `deliver.py`, `sync.py`, `edits.py`, `materialized.py`, `safedir.py`, `skillfile.py`, `rules.py` |
| Running safely | `jobs.py`, `locks.py`, `spawn.py`, `runner.py`, `accounts.py`, `identity.py`, `workspace.py`, `git.py`, `paths.py`, `config.py`, `log.py`, `fsutil.py`, `profile.py` |
| In-session skill | `skills/learn/SKILL.md` |
| Platform checks | `spikes/`: what only a live session can confirm |
| Vendored UI libraries | `claudalyst/vendor/`, refreshed by `scripts/vendor.py` |

Each module opens with a docstring that states what it guarantees. Read it before you change the module. Only the terminal app imports the vendored libraries; hooks and workers use the standard library alone.

<p><sub><a href="#top">Back to top</a></sub></p>
