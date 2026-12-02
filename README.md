<p>
  <a id="readme-top"></a>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/hero-light.svg">
    <img src="assets/hero-light.svg" alt="Claudalyst: an open loop around a red point. A Claude Code plugin: you corrected Claude, the next session forgot, and now the correction comes back as a rule" width="100%">
  </picture>
</p>

<p>
  <a href="./README.md"><img src="https://img.shields.io/badge/Claudalyst-v0.2.0%20%C2%B7%20Claude%20Code%20plugin%20%C2%B7%20Python%203.9%2B%20%C2%B7%20Bundled%20CLI%20%C2%B7%20MIT-C1121F?style=for-the-badge&labelColor=0B0B0B" alt="Claudalyst v0.2.0 · Claude Code plugin · Python 3.9+ · Bundled CLI · MIT"></a>
</p>

<p>
  <img src="https://img.shields.io/badge/Claude%20Code-%230B0B0B.svg?style=for-the-badge&logo=claude&logoColor=C1121F" height="22" alt="Claude Code"/>
  <img src="https://img.shields.io/badge/Python-%230B0B0B.svg?style=for-the-badge&logo=python&logoColor=C1121F" height="22" alt="Python"/>
  <img src="https://img.shields.io/badge/SQLite-%230B0B0B.svg?style=for-the-badge&logo=sqlite&logoColor=C1121F" height="22" alt="SQLite"/>
  <img src="https://img.shields.io/badge/Git-%230B0B0B.svg?style=for-the-badge&logo=git&logoColor=C1121F" height="22" alt="Git"/>
  <img src="https://img.shields.io/badge/Linux-%230B0B0B.svg?style=for-the-badge&logo=linux&logoColor=C1121F" height="22" alt="Linux"/>
</p>

<p>
  <a href="#see-it-run"><b>Demo</b></a> ·
  <a href="#why-claudalyst"><b>Why Claudalyst</b></a> ·
  <a href="#how-it-works"><b>How it works</b></a> ·
  <a href="#quick-start"><b>Quick start</b></a> ·
  <a href="#settings"><b>Settings</b></a> ·
  <a href="#commands"><b>Commands</b></a> ·
  <a href="#safety-guarantees"><b>Safety</b></a> ·
  <a href="#contributing"><b>Contributing</b></a> ·
  <a href="#license"><b>License</b></a>
</p>

Claudalyst is a Claude Code plugin that learns from your sessions. A correction you type, such as telling Claude never to edit a merged migration, becomes a short rule that later sessions in that repository start with. A procedure you work out by trial and error becomes a small skill that Claude Code loads on demand.

> [!IMPORTANT]
> A lesson needs evidence in words you typed yourself: pasted text, tool output and Claude's own replies never count as that evidence. The lesson's wording is written by a model, so every new item starts unconfirmed, and you can confirm, correct or remove it.

## See it run

<p>
  <img src="assets/terminal.svg" alt="In a first session Claude edits a merged migration, the user types a correction (never edit those, add a new one) and confirms the batched procedure that added NOT NULL without a lock. After the session ends Claudalyst writes one rule and one skill in the background; the next session starts with the rule and Claude writes a new migration instead, and claudalyst review lists both items as unconfirmed until the user confirms the rule" width="100%">
</p>

## Why Claudalyst

| Where sessions go wrong                   | What Claudalyst does                                                                                                                                                                                       |
| ----------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **The same correction, every week.**      | A correction you type becomes one imperative rule with its reason. The rule is printed at the start of every later session in that repository. A rule about you applies everywhere once you confirm it, or once a second repository's sessions show the same lesson (the `personal_rules` setting can make it immediate). |
| **Hard-won procedures get lost.**         | A procedure that took trial and error becomes a skill with *When to use*, *Steps*, *Pitfalls* and *Verification*. Claudalyst writes it into the repository, where Claude Code loads it on demand. |
| **Notes pile up and crowd the context.**  | Rules fit fixed budgets of 4,000 characters for rules about you and 4,000 for the repository's rules. A weekly upkeep merges near-duplicates, archives unconfirmed skills nobody loads, and flags items that went stale. |
| **Transcripts are untrusted input.**      | A lesson must cite words you typed, checked in code. Text pasted into the session, tool output, files and Claude's replies never count as that evidence, however they are phrased. |
| **A lesson stays stuck in one repository.** | A repository's item reaches another repository only after that repository's own sessions give evidence for it. A lesson about you goes everywhere once it is earned, as above. A session in one repository never changes what another repository learned. |

## How it works

```mermaid
flowchart LR
  subgraph capture [Capture]
    direction TB
    hooks["Session end, compaction,<br/>session start"] --> queue[(Job queue)]
  end
  subgraph learn [Learn in the background]
    direction TB
    condense[Condense and scrub] --> gate[Gate] --> screen["Screen<br/>Sonnet, low effort"] --> write["Write<br/>Opus, medium effort"] --> validate[Validate in code]
  end
  subgraph deliver [Deliver]
    direction TB
    store[(Store)] --> rules[Rules at session start]
    store --> skills["Skills in<br/>.claude/skills/learned-*"]
    store --> review[Your review]
  end
  capture --> learn --> deliver

  classDef step fill:#0B0B0B,stroke:#C1121F,stroke-width:2px,color:#F5F5F5
  classDef data fill:#C1121F,stroke:#C1121F,stroke-width:2px,color:#FFFFFF
  class hooks,condense,gate,screen,write,validate,rules,skills,review step
  class queue,store data
  style capture fill:none,stroke:#C1121F,stroke-width:1.5px,stroke-dasharray:4 3,color:#C1121F
  style learn fill:none,stroke:#C1121F,stroke-width:1.5px,stroke-dasharray:4 3,color:#C1121F
  style deliver fill:none,stroke:#C1121F,stroke-width:1.5px,stroke-dasharray:4 3,color:#C1121F
  linkStyle default stroke:#C1121F,stroke-width:2px
```

1. **Capture.** At the end of a session and before a compaction, a hook queues the new part of the transcript. At the next session start, it also catches up recent sessions that grew after they were queued. Hooks never call a model and never block your session.
2. **Condense.** A detached worker turns the transcript into a compact text. Each line says who wrote it: words you typed, pastes, tool output, Claude's replies. Secrets and home paths are scrubbed before any model sees the text.
3. **Gate.** A segment with no turn you typed is skipped. So is a short one with no tool errors and no skill loads. Neither costs a model call.
4. **Screen and write.** A small model proposes at most five candidate lessons per segment, and a stronger model writes them as rules or skills. Both run through your own `claude` login, in print mode, with no tools.
5. **Validate.** Code checks every answer: the quote against your typed words, the shape, size and form, secrets and home paths, your earlier removals, and a trigger test for each new skill. Anything that fails is dropped.
6. **Deliver.** Rules are printed at session start. Skills are written to `.claude/skills/learned-*/` in the repository. They are brought up to date at each session start and after each background job, so a skill learned at a compaction is usable in the same session.

## Quick start

### Install

Claudalyst is built and tested on Linux and WSL.

| Requirement                         | Why Claudalyst needs it                                                                                                 | Get it                                                                                      |
| ----------------------------------- | ----------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| Claude Code, logged in              | Runs the hooks, and the background worker uses its `claude` command for the model calls.                                | [Claude Code](https://docs.anthropic.com/en/docs/claude-code)                               |
| Python 3.9 or newer on `PATH` (3.11+ recommended)       | Hooks and workers use the standard library. The terminal app includes pinned UI libraries. The launcher finds `python3`, `python` or the `py` launcher.           | Your distribution's `python3` package.                                                      |
| SQLite 3.24 or newer                | Holds the store. It is the version built into Python's `sqlite3` module.                                                | Check with `python3 -c 'import sqlite3; print(sqlite3.sqlite_version)'`.                    |
| Git                                 | Claude Code uses Git to fetch the marketplace. Claudalyst uses it to identify checkouts. A folder outside Git is identified by its path. | Your distribution's `git` package. |

**From a terminal.** The installer checks these requirements, installs the plugin through Claude Code, and puts the `claudalyst` command in `~/.local/bin`:

```sh
curl -fsSL https://github.com/catanet/claudalyst/releases/latest/download/install.sh | sh
```

To read it before it runs, download it and its checksum from the same release, check it with `sha256sum -c install.sh.sha256`, read it, then run `sh install.sh`. Add `--version v0.3.0` to pin a release on a new install. Running it again brings an existing install up to date.

**From Claude Code.** Add this repository as a marketplace and install the plugin, then add the terminal command:

```text
/plugin marketplace add catanet/claudalyst
/plugin install claudalyst@claudalyst
```

```sh
sh "<plugin folder>/hooks/launch.sh" launcher
```

Either way, start Claude Code, or run `/reload-plugins` in a running session. The hooks start working at your next session.

> [!TIP]
> Once installed, Claudalyst learns in every repository you open. Run `pause` in a repository it should leave alone, or set `CLAUDALYST_DISABLE=1` to switch everything off.

### First steps

1. **Finish setup.** Run `claudalyst` in your repository. The first run walks you through the settings, and Settings lets you repeat it.
2. **Work as usual.** Correct Claude when it gets something wrong, in your own words. When something took several tries, say what finally worked.
3. **Start the next session.** Its context opens with the new rules and a one-line notice of how many items changed since your last review.
4. **Review.** Open Browse learnings in `claudalyst`. Confirm what is right, correct what is close, and remove what is wrong. A removed item is never learned again in that repository unless you restore it.

The terminal app keeps learning counts, queue activity, the last run, and the hourly limit in the footer. Press `?`, or F1 in a text field, to show the current view's keys. Letter keys work the same with Caps Lock on. On Home, `b` opens Browse, `r` opens Queue and runs, `s` opens Settings, `p` pauses or resumes learning in this repository after one question, `l` learns from past sessions, and `q` returns to the shell. Anything you queue starts a worker at once.

- **Browse.** Press `/` to find learnings across all pages of the current filter. Results update as you type. Enter returns focus to the results. Press `f` to open the filter panel under the list. It filters by state, by kind (rules or skills), and by scope (this repository or everywhere), and shows beside each choice how many learnings it would leave. Move with the arrow keys and press Space to apply a choice: the list updates while the panel stays open. Enter applies and closes, `x` clears every filter, and Esc closes the panel. Use `s` for the next sort order, and `[` / `]` or PgUp / PgDn for paging. A page holds as many learnings as the terminal shows and refits when you resize it. Space marks a row, `a` toggles all marks on the page, and Enter opens bulk actions. Marks stay selected across pages, searches, and sort orders. Changing the filter clears them. Esc closes help, clears marks, or clears an applied search before leaving the view.
- **Queue and runs.** One table lists waiting jobs and recent runs with their kind, status or result, time, and duration, and refreshes itself every two seconds. The focused row shows more detail. Press `/` to find a job, Ctrl+R to refresh now, or `r` to run queued jobs now. Open a job and press `l` for its log, or `r` to run it now. Esc returns to the list.
- **Settings and edits.** Press `/` in Settings to find a label, configuration key, value, or purpose. During setup and learning edits, Esc revisits the previous field with its draft intact. Review additions and removals before saving. Use PgUp and PgDn to read long previews, diffs, and logs.

The app shows the caret in editable text fields and restores it when you return to your shell. Mouse pointer visibility follows your terminal's hide-while-typing setting. Set `NO_COLOR=1` for monochrome. Selection markers, diff prefixes, and state labels work in both color modes.

Browse offers **Fill missing titles and descriptions** and its `p` shortcut when the current filter includes a learning with a blank title or description. A rule with a blank title displays the opening words of its text until you save or fill its title. After you confirm, the app queues all eligible learnings in repository scope, including everywhere learnings. The worker uses saved learning content, the configured model, and the usual hourly budget. It writes standalone titles of at most 16 words and fills blank descriptions. Open **Queue and runs** to start the worker.
5. **Optional:** run `backfill` to learn from the sessions of the last 30 days in this repository.

<details>
<summary><b>Pacing and cost</b></summary>

<br>

Every model call runs through your own `claude` login and counts toward your plan's usage. By default, each account runs at most 6 background jobs per hour, and a backfill is spread over as many hours as it needs. The screen step uses Sonnet at low effort and the write step uses Opus at medium effort. Segments that cannot hold a lesson are skipped before any model call. A job stopped by a usage limit waits until the limit resets and is never dropped. A network or server failure is retried with backoff, up to six times, without using up the job's retries.

</details>

<details>
<summary><b>Configuration</b></summary>

<br>

Claudalyst runs on built-in defaults. To change one, put its key in `config.json` in the store folder. Each key overrides one default, and a value of the wrong type is ignored. The common ones:

| Key                                                  | Default            | What it sets                                                       |
| ---------------------------------------------------- | ------------------ | ------------------------------------------------------------------ |
| `screen_model`, `screen_effort`                      | `sonnet`, `low`    | The model and effort that propose candidates.                      |
| `write_model`, `write_effort`                        | `opus`, `medium`   | The model and effort that write rules and skills.                  |
| `hourly_job_budget`                                  | `6`                | Background jobs per account per hour.                              |
| `user_rule_budget`, `repo_rule_budget`               | `4000`, `4000`     | Characters of rules printed at session start, per section.         |
| `max_skills_per_repo`                                | `30`               | Learned skills written into one repository.                        |
| `prefix`                                             | `learned-`         | The folder prefix of learned skills.                               |
| `upkeep_interval_days`                               | `7`                | Days between upkeep passes.                                        |

</details>

<details>
<summary><b>Where things live</b></summary>

<br>

There is one store per OS user, whatever the Claude Code configuration folder:

- **Linux and WSL:** `$XDG_DATA_HOME/claudalyst`, or `~/.local/share/claudalyst`.
- **macOS:** `~/Library/Application Support/claudalyst`.
- **Windows:** `%LOCALAPPDATA%\claudalyst`.

The store holds `state.db`, the item files, `config.json`, `logs/` and the job queue. `CLAUDALYST_HOME` moves it, and `status` prints its location. The store folder is private to you (mode 0700, files 0600), and logs hold reason codes only, never transcript text.

In a repository, Claudalyst writes only `.claude/skills/learned-*/` and, unless `git_exclude` is `off`, adds one line, `/.claude/skills/learned-*/`, to the local `.git/info/exclude`, so git does not show the skills. When a repository cannot be written to, the session start lists the skills as an index that points to the store's copies.

</details>

### Upgrading and rolling back

Before updating, close every Claude Code session and Claudalyst app that uses the store. Wait for workers, upkeep, and other Claudalyst commands to finish. Copy the whole store to a private folder outside it. Include `state.db`, any `state.db-wal` and `state.db-shm` files, and the entire `jobs/` folder. This keeps pending jobs with the database offsets that track them.

Run `claudalyst update` to update each install in its own scope. It sees the installs of one Claude Code configuration folder, so run it again with `CLAUDE_CONFIG_DIR` set for each other folder that uses the store. If it reports a failed install, rerun it before opening a session: an install left on 0.1.0 cannot open a store that a newer install upgraded. The launcher in `~/.local/bin/claudalyst` reads the installation record each time it runs. The update reports the version change and refreshes the launcher when needed. Marketplace updates are manual unless you enable auto-update under Marketplaces in `/plugin`.

If the shell cannot find `claudalyst`, or `claudalyst update` prints a command list that ends with `purge --yes`, the install predates the update command. Run the installer again: it updates the user install and adds the command.

```sh
curl -fsSL https://github.com/catanet/claudalyst/releases/latest/download/install.sh | sh
```

The installer adds a user install where none exists. To keep a project or local install from 0.1.0 in its own scope, update it from its repository instead, with `CLAUDE_CONFIG_DIR` set when it lives in another configuration folder. Use `-s local` for a local install. The last line adds the `claudalyst` command, which a 0.1.0 install lacks; the plugin folder is the install's `installPath` in `claude plugin list --json`.

```sh
claude plugin marketplace update claudalyst
claude plugin update claudalyst@claudalyst -s project
sh "<plugin folder>/hooks/launch.sh" launcher
```

Run `claudalyst status` after updating to migrate an older store. A session that opens before migration finishes starts without learned rules. It tells you whether it started a background worker. If the upgrade stays pending, run `claudalyst status` to finish it. A session that ends during the upgrade is not learned automatically. After the upgrade, run `claudalyst backfill --days 1` in its repository to pick it up. Later sessions can load rules once the upgrade finishes. Migration from v10 saves a database copy in `archive/state-v10-<time>.db`. That copy contains only the database.

To roll back from 0.2.0, close the same sessions and apps and wait for writers to finish again. Run `claude plugin list` and note each Claudalyst install and its scope, from any marketplace: an install left on 0.2.0 would upgrade the restored store again. With the sessions still closed, uninstall any from another marketplace with `claude plugin uninstall claudalyst@<marketplace> -s <scope>`. Then pin this marketplace to the 0.1.0 release and reinstall the plugin in each scope it had. Removing the marketplace also uninstalls the plugins installed from it; learned rules stay. Repeat this in each configuration folder that uses the store, with `CLAUDE_CONFIG_DIR` set for it. 0.1.0 has no terminal command, so remove it too.

```sh
claude plugin list
claude plugin marketplace remove claudalyst
claude plugin marketplace add catanet/claudalyst#v0.1.0
claude plugin install claudalyst@claudalyst -s user
rm ~/.local/bin/claudalyst
```

Reinstall a project or local install from its repository with `-s project` or `-s local` in place of `-s user`. Then move the upgraded store aside and put the complete pre-upgrade copy back at its original path before opening a session. Learnings and queued work resume from the snapshot.

## Settings

Four choices decide how far Claudalyst acts on its own. Run `init` (or ask `/claudalyst:learn` to set Claudalyst up) to pick them; until you do, the defaults below apply and each session start carries a one-line reminder. Change one later with `config set KEY VALUE`, and see them all with `config`.

| Setting | Default | Choices |
| --- | --- | --- |
| `shared_edits` | `local` | When you edit a learned skill that is also used elsewhere: `local` makes the edit a copy for this repository only; `global` changes the shared skill everywhere. |
| `edits_confirm` | `yes` | What an edit in a learned skill folder does: `yes` imports it as your confirmation; `no` imports it unconfirmed until you review it; `propose` holds it as a pending proposal you `accept` or `reject` in review: the proposal is saved in the private store, and the skill itself does not change until you accept it. |
| `personal_rules` | `hold` | When a rule about you applies everywhere: `hold` waits until you confirm it or a second repository shows the same lesson; `immediate` applies it at once, unconfirmed. |
| `git_exclude` | `on` | Whether Claudalyst adds `/.claude/skills/learned-*/` to the repository's local `info/exclude`; with `off`, add it yourself or the skills show in `git status`. |

Nothing in a file proves whether you or Claude edited it, which is why the edit settings are yours to choose.

## Commands

Inside Claude Code, run `/claudalyst:learn` and say what you want; the skill runs these commands for you. From a shell, use `claudalyst <command>` after setup, or `sh <plugin folder>/hooks/launch.sh <command>`.

Run `claudalyst --help` to list commands by task. Run `claudalyst update --help` or `claudalyst help update` to see the usage and options for one command.

| Command                                | What it does                                                                                                                              |
| -------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `list [--filter F] [--sort ORDER] [--page N] [--json]` | Browse this repository's rules and skills. Sort by `updated`, `scope`, `newest`, or `oldest`. Outside a repository, browse everywhere rules. |
| `show ID [--json]` | Read a learning, its scope and evidence dates. Open it in Browse to read the evidence. |
| `queue [--json]` | See the current account's queue, wait reasons and recent runs. |
| `retry JOB_ID` | Make a pending job due now and start a worker. Attempts and the account cooldown still apply. |
| `run` | Make queued jobs due now and start a worker on your Claude plan. A usage-limit wait still applies. It never asks first; `--yes` is still accepted. |
| `review [--page N]`                    | Shows what changed since the last review, grouped by repository, with pending proposals and the checkout each came from. `--page` reaches older proposals. |
| `proposal ID`                          | Prints the change a pending proposal would make, before you accept or reject it. |
| `confirm --all [--receipt R]`, `confirm ID...` | Marks items as confirmed. `--all` confirms only the items a review showed, at the revision it showed: the review whose receipt `R` it names, or the only review waiting. |
| `remove ID...`, `forget ID...`         | Removes items and remembers the removal. `--repo R` limits it to one repository.                                                          |
| `restore ID...`                        | Brings a removed item back. `--repo R` limits it to one repository.                                                                       |
| `edit ID`, `save ID --file PATH`       | Corrects an item. `edit` prints its fields with a `revision`, and `save` takes the corrected fields back.                                 |
| `capture [--session ID] [--hint TEXT]` | Queues a session's recent part now, with a note on what to look at. With `--session`, that session, refused when it is not this repository's on this account; without it, the most recently started session of this repository on the shell's account. A shell whose account cannot be told needs `--session`. |
| `init`, `config`, `config set KEY VALUE` | Shows the setup choices or updates a setting, including models, efforts, hourly and rule budgets, and nested `limits.NAME` values. Enter `exclude_globs` as a comma-separated list. |
| `accept ID`, `reject ID`              | With `edits_confirm` set to `propose`: imports a proposed folder edit, or drops it and restores the stored version at the next session start there. |
| `status`                               | Prints counts per repository, recent runs and failures, sync conflicts, and where the files are, as JSON.                                  |
| `pause`, `resume`                      | Stops or restarts learning for the current repository or folder. Work written before the pause is still learned, and session work written while paused is skipped. An edit you make to a learned folder while paused is kept and imported when you resume. |
| `backfill [--days N] [--session ID] [--no-worker]`   | Queues this repository's sessions from the last 30 days (or N) on the current account, oldest first. `--no-worker` queues them for a later run. `--session` names the account, as for `capture`. |
| `purge --yes`                          | Removes everything Claudalyst wrote (see [Uninstall](#uninstall)). The skill never offers it.                                             |
| `version`, `--version`                 | Prints the installed version.                                                                                                             |
| `launcher`                             | Writes the `claudalyst` command to `~/.local/bin`, and says how to add that folder to `PATH` when it is missing.                          |
| `update`                               | Updates each install of Claudalyst through Claude Code, in its own scope, and refreshes the `claudalyst` command.                         |
| `uninstall [--purge] [--yes]`          | Uninstalls Claudalyst from Claude Code and removes the `claudalyst` command (see [Uninstall](#uninstall)). In a terminal it asks once; elsewhere it needs `--yes`. |

You can also edit a learned skill's folder in the repository directly. At the next sync, your edit is imported into the store. An edit to a skill that is also used in other repositories follows the `shared_edits` setting: by default it becomes this repository's own copy, and the original stays unchanged everywhere else. While a repository is paused, edits wait and are imported when you resume. With `edits_confirm` at `yes` (the default), an imported edit confirms the skill, and deleting the line that says it is not yet confirmed confirms it; with `no`, that line comes back until you confirm the skill in review; with `propose`, the edit waits in review for you to accept or reject it. Deleting the folder removes the skill from this repository. When every learned folder of a checkout is gone at once, as in a fresh clone, Claudalyst treats it as a wipe and writes them all again. To remove your only learned skill, use `remove`.

## Safety guarantees

- **Only your typed words count as evidence.** A correction must quote words you typed in that session, and every lesson must cite a line you typed. A pasted block, a tool result, a file, an accepted prompt suggestion and Claude's replies never count as evidence: the condenser fences them, and the check compares quotes against your typed text in code. The wording of the lesson is the model's (see Known limits).
- **Scrubbed before any model sees it.** Secrets and home paths are removed before any model sees a transcript, and every item is scanned for them again before it is stored.
- **Model output is untrusted.** Every answer must match a strict schema. Sizes, forms and quotes are checked in code, and an answer that fails is dropped, never repaired by guesswork.
- **Model calls run without tools.** Each call runs `claude -p` in print mode with no tools, no MCP servers and no saved session, taking at most a few turns so that an answer that does not match the schema can be corrected. The worker marks its own runs, so its sessions are never learned from.
- **Repositories are written narrowly.** Claudalyst writes only `.claude/skills/learned-*/`, through directory descriptors that never follow a symbolic link. It removes only a folder whose `SKILL.md` carries the id it recorded, and only files it wrote. Folders you made yourself are never touched.
- **Git commands are read-only.** Claudalyst never commits and never edits `.gitignore`. Its one write to git metadata is the fixed line `/.claude/skills/learned-*/` in the local `info/exclude`, appended once, refused when that file is a link, and skipped when `git_exclude` is `off`.
- **Your decisions hold.** A removed item stays removed in that repository, and no later patch or merge brings it back. A pause stops learning from sessions there; edits you make meanwhile wait until you resume. A repository's sessions never change another repository's items, and its folder edits do not either unless you set `shared_edits` to `global`.
- **Hooks stay out of your way.** They never call a model and never block your session: when the store is busy, they skip their work. They always exit 0 and print nothing except the session-start context.
- **Concurrent use is safe.** Several sessions, accounts and workers can run at once. Jobs are claimed atomically, and each write to an item checks the revision it read.

> [!NOTE]
> Nothing leaves your machine except the model calls made through your own `claude` login. Claudalyst has no server, no telemetry and no network code of its own.

## Known limits

- Linux and WSL only for now. macOS and native Windows come later and are not verified yet.
- Lessons come from sessions in Claude Code. Other tools' histories are not read.
- Code verifies that a correction quotes words you typed, but the rule's wording is the model's: it can say more than the quote does. A procedure is judged by the model against the steps it saw, and code cannot verify that it is right. Review new items before you rely on them.
- Learning costs model usage on your plan. The pacing above keeps it bounded, not free.

> [!WARNING]
> A learned item is a suggestion from your own history, not a verified fact. Unconfirmed items say so in every session. Claude is told to follow you and the repository when an item conflicts with either.

## Documentation

| Guide                                            | Read it for                                                                                                 |
| ------------------------------------------------ | ----------------------------------------------------------------------------------------------------------- |
| [The learn skill](skills/learn/SKILL.md)         | What `/claudalyst:learn` does in a session, and the commands it runs.                                        |
| [Contributing](CONTRIBUTING.md)                  | Setting up, running the tests and the type check, and how a change gets reviewed and merged.                 |
| [Coding guidelines](CODING_GUIDELINES.md)        | The rules the code follows: trust boundaries, portability, tests, types and writing style.                  |
| [Security policy](SECURITY.md)                   | The threat model, and how to report a vulnerability privately.                                             |
| [Platform checks](spikes/)                       | Hands-on checks that only a live Claude Code session can confirm, per platform.                             |

## Uninstall

Run `claudalyst uninstall`. It asks once.

- It uninstalls the plugin for your user and in each folder where you installed it only for yourself.
- It keeps an install in a repository's shared settings because it belongs to everyone who uses that repository. It names the install so you can remove it there with `/plugin`.
- It removes this repository's marketplace if the registered source matches and the inventory shows no plugin using it.
- It keeps the launcher if the inventory still lists a Claudalyst install or you uninstall from an alternate Claude Code configuration folder. Otherwise it checks the launcher for Claudalyst's ownership marker before removing it. The inventory covers one configuration folder, so if another folder still has Claudalyst installed, add the command back from there with `sh "<plugin folder>/hooks/launch.sh" launcher`.

What Claudalyst learned stays, so a reinstall picks it up. Add `--purge` to delete it first, as `purge --yes` does below. To uninstall by hand instead:

1. **Optional:** run `purge --yes` first.
   - **Which store it acts on:** the folder `CLAUDALYST_HOME` points to, or the default store folder. A relative `CLAUDALYST_HOME` is ignored, and the default location is used. Check that `status` shows the store you mean.
   - **When it refuses:** on a folder that is not a Claudalyst store, and while anything is using the store: a worker, upkeep, another command or a session start. Try again a moment later. On a filesystem whose file locking fails with an error, such as a network share without its lock service, it refuses every time with `store-busy`, while everything else keeps working. Delete such a store and its learned skill folders by hand. A filesystem that reports file locking as not supported is purged as usual.
   - **Stores it never purges:** a store gets its marker file only when Claudalyst creates the folder or finds it empty. A store made before the marker existed, or a folder that already held other files, keeps working but is never purged automatically. Check such a folder and delete it by hand.
   - **What it removes:** the learned skill folders it wrote in every checkout it knows, then the store. When it empties the store folder but may not remove it, because the folder that holds it (or holds the link to it) does not allow that, or it is a mount point, the purge still finishes and names it on a `left ...` line after `purged`. Delete it by hand.
   - **What stays:** the line in each repository's `.git/info/exclude`, and a small lock folder named `.<store folder name>.lifetime` next to the store, which keeps concurrent commands safe. Both are harmless, and you can delete them by hand once no purge is left to finish.
   - **What it keeps:** a learned skill folder holding files or folders you changed or added after Claudalyst wrote it. That includes one whose `SKILL.md` no longer carries the id line Claudalyst wrote, unless it is known to be another folder than the one Claudalyst wrote: then its checkout is skipped instead (see **What it skips**). Purge keeps it, names it on a `kept ...` line after `purged`, and you delete it by hand. A learned skill folder you emptied completely is removed, unless an older version of Claudalyst wrote it, before Claudalyst recorded which folder it wrote: that folder stays, and its checkout is named on a `skipped ...` line.
   - **When a purge stops before it finishes** (incomplete or interrupted): run it again, even when only an empty store folder is left. The purge that finishes still names the folders it kept that are still there. Until then they are recorded in the store's database, and from just before that database goes, in the lock folder next to the store. A purge that stops after it removed the store's database also prints its `kept ...` and `skipped ...` lines itself, before `claudalyst: purge-incomplete`. Once the database is gone, the retry removes only Claudalyst's own folders that are empty, then the store folder if nothing else is in it. Your own files there stay. It does that only in the store folder the stopped purge was removing, which it knows by a mark the purge put on that folder (an extended attribute). When it cannot tell that the folder at the store's path now is that one, the retry touches nothing in it, names it on a `left ...` line, and finishes. That is the case when the store was moved, or deleted and a new folder made there, when the store folder is a link whose folder the stopped purge had already removed, and on a file system that does not keep extended attributes. Delete the old store folder by hand, there or wherever it went. A folder that is a Claudalyst store again, because a session or a command made one at that path since, is different: `purge --yes` purges that store as it purges any store, keeping its changed folders and skipping its missing checkouts by the same rules, and also names the folders and checkouts the stopped purge kept and skipped. When the stopped purge's folder was moved away first, nothing in it is touched and no line names it: delete it by hand where it went. When an entry there has one of Claudalyst's names but is not an empty folder, such as a `logs` folder with your files in it, it refuses with `purge-incomplete` and changes nothing: move them out, or delete that folder by hand, and run it again. It also refuses with `purge-incomplete` while the record in the lock folder cannot be read, and keeps that record. A folder put at a kept folder's path since then is not the one it kept, and it is left alone. When the checkout that held a kept folder was moved since, or another checkout now holds its path, that checkout is named on a `skipped ...` line instead. One case names nothing: when the store folder is a link, and a purge stopped after it removed both the folder the link points to and the link, before it printed its lines, the retry answers `not-a-store`. Its record is then still in the lock folder next to the folder the link pointed to, `.<that folder's name>.lifetime/purge-left.json`: delete the folders it lists by hand.
   - **What it skips:** a checkout, or its `.claude/skills` folder, that is missing at purge time (moved, renamed or unmounted). Also skipped is a checkout where a learned skill folder lacks the id line Claudalyst wrote and is not the folder Claudalyst wrote. This happens when another repository now holds the checkout's path, or when the folder was copied or made again. Purge still succeeds, names the checkout on a `skipped ...` line after `purged`, and you delete its learned skill folders in `.claude/skills` by hand where you find them. A checkout whose remote changed is purged as usual.
2. Run `/plugin uninstall claudalyst@claudalyst`, and delete `~/.local/bin/claudalyst`.

Uninstalling alone leaves the store and the learned skill folders in place.

## Contributing

Contributions are welcome. Read [CONTRIBUTING.md](CONTRIBUTING.md) before you open a pull request, and [CODING_GUIDELINES.md](CODING_GUIDELINES.md) before you write code. Report security problems privately, as [SECURITY.md](SECURITY.md) describes, never in a public issue.

## License

MIT. Copyright (c) 2026 Catalyst. See [LICENSE](LICENSE).

<p>
  <a href="https://github.com/catanet"><img src="https://img.shields.io/badge/GitHub-catanet-C1121F?style=for-the-badge&labelColor=0B0B0B&logo=github&logoColor=white" height="22" alt="GitHub"/></a>
  <a href="mailto:catanet@pm.me"><img src="https://img.shields.io/badge/Contact-catanet%40pm.me-C1121F?style=for-the-badge&labelColor=0B0B0B&logo=protonmail&logoColor=white" height="22" alt="Contact"/></a>
  <a href="CONTRIBUTING.md"><img src="https://img.shields.io/badge/Guide-Contributing-C1121F?style=for-the-badge&labelColor=0B0B0B&logo=readthedocs&logoColor=white" height="22" alt="Contributing"/></a>
</p>

<p><sub><a href="#readme-top">Back to top</a></sub></p>
