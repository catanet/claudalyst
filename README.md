<p>
  <a id="readme-top"></a>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/hero-light.svg">
    <img src="assets/hero-light.svg" alt="Claudalyst: an open loop around a red point. A Claude Code plugin: you corrected Claude, the next session forgot, and now the correction comes back as a rule" width="100%">
  </picture>
</p>

<p>
  <a href="./README.md"><img src="https://img.shields.io/badge/Claudalyst-v0.3.1%20%C2%B7%20Claude%20Code%20plugin%20%C2%B7%20Python%203.9%2B%20%C2%B7%20Terminal%20app%20%C2%B7%20MIT-C1121F?style=for-the-badge&labelColor=0B0B0B" alt="Claudalyst v0.3.1 · Claude Code plugin · Python 3.9+ · Terminal app · MIT"></a>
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
  <a href="#why-claudalyst"><b>Why</b></a> ·
  <a href="#how-it-works"><b>How it works</b></a> ·
  <a href="#install"><b>Install</b></a> ·
  <a href="#first-steps"><b>First steps</b></a> ·
  <a href="#several-claude-code-accounts"><b>Accounts</b></a> ·
  <a href="#settings"><b>Settings</b></a> ·
  <a href="#commands"><b>Commands</b></a> ·
  <a href="#safety"><b>Safety</b></a> ·
  <a href="#documentation"><b>Docs</b></a>
</p>

Claudalyst is a Claude Code plugin that learns from your sessions. A correction you type, such as telling Claude never to edit a merged migration, becomes a short rule that later sessions in that repository start with. A procedure you work out by trial and error becomes a small skill that Claude Code loads on demand. The `claudalyst` terminal app lets you read, confirm, correct or remove all of it.

> [!IMPORTANT]
> A lesson needs evidence in words you typed yourself: pasted text, tool output and Claude's own replies never count as that evidence. The lesson's wording is written by a model, so every new item starts unconfirmed, and you can [confirm](#confirm), [correct](#correct) or [remove](#remove) it.

## See it run

<p>
  <img src="assets/app-tour.svg" alt="A terminal in a demo repository: typing claudalyst opens Home, Enter opens Browse learnings with seven rules and skills, the cursor moves down the list and back, and Enter opens the rule to add a new migration instead of editing a merged one, with the words that taught it; Esc goes back and q returns to the shell" width="100%">
</p>

A recording of the real app in a demo repository: open it, browse the learnings, and read one rule with the words that taught it.

## Why Claudalyst

| Where sessions go wrong                   | What Claudalyst does                                                                                                                                                                                       |
| ----------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **The same correction, every week.**      | A correction you type becomes one imperative rule with its reason, printed at the start of every later session in that repository. A rule about you applies everywhere once you confirm it, or once a second repository's sessions show the same lesson. |
| **Hard-won procedures get lost.**         | A procedure that took trial and error becomes a skill with *When to use*, *Steps*, *Pitfalls* and *Verification*, written into the repository where Claude Code loads it on demand. |
| **Notes pile up and crowd the context.**  | Rules fit fixed budgets. A weekly upkeep merges near-duplicates, archives unconfirmed skills nobody loads, and flags items that went stale. |
| **Transcripts are untrusted input.**      | A lesson must cite words you typed, checked in code. Pasted text, tool output, files and Claude's replies never count as that evidence, however they are phrased. |
| **A lesson stays stuck in one repository.** | A repository's item reaches another repository only after that repository's own sessions give evidence for it. A session in one repository never changes what another repository learned, except that the repository a shared item (rule or skill) came from can still improve it everywhere. |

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

1. **Capture.** At the end of a session and before a compaction, a hook queues the new part of the transcript. Hooks never call a model and never block your session.
2. **Learn.** A background worker scrubs secrets and home paths, skips parts with nothing to learn, and asks a small model for candidate lessons and a stronger one to write them. Both run through your own `claude` login, with no tools.
3. **Validate.** Code checks every answer: the quote against your typed words, the shape and size, secrets, and your earlier removals. Anything that fails is dropped.
4. **Deliver.** Rules are printed at session start. Skills are written to `.claude/skills/learned-*/` in the repository, so a skill learned at a compaction is usable in the same session.

[ARCHITECTURE.md](ARCHITECTURE.md) follows each step in detail.

## Install

Claudalyst is built and tested on Linux and WSL. It needs:

- **Claude Code**, logged in. The hooks run in it, and the background worker uses its `claude` command for the model calls.
- **Python 3.9 or newer** on `PATH` (3.11+ recommended), with SQLite 3.24 or newer, which Python includes on current distributions.
- **Git**, which Claude Code uses to fetch the plugin.

**From a terminal.** The installer checks these, installs the plugin through Claude Code, and adds the `claudalyst` command to `~/.local/bin`:

```sh
curl -fsSL https://github.com/catanet/claudalyst/releases/latest/download/install.sh | sh
```

To read it first, download `install.sh` and `install.sh.sha256` from the [latest release](https://github.com/catanet/claudalyst/releases/latest), check it with `sha256sum -c install.sh.sha256`, then run `sh install.sh`.

**From Claude Code.** Add the marketplace and install the plugin, then add the terminal command:

```text
/plugin marketplace add catanet/claudalyst
/plugin install claudalyst@claudalyst
```

```sh
sh "<plugin folder>/hooks/launch.sh" launcher
```

Either way, start Claude Code, or run `/reload-plugins` in a running session. Learning starts with your next session.

> [!TIP]
> Once installed, Claudalyst learns in every repository you open. Press `p` in the app, or run `claudalyst pause`, in a repository it should leave alone. Set `CLAUDALYST_DISABLE=1` to switch off every hook, the terminal app (`claudalyst` alone, and `claudalyst init` on a terminal), the commands `list`, `show`, `capture` and `backfill`, and the background `worker` and `upkeep` that start afterward; `config set`, `remove`, `purge` and the other commands still run, and `init` without a terminal still lists the settings and how to set them.

## First steps

1. **Finish setup.** Run `claudalyst` in your repository. The first run asks how far it may act on its own (see [Settings](#settings)) and offers to learn from your past sessions there.
2. **Work as usual.** Correct Claude in your own words when it gets something wrong. When something took several tries, say what finally worked.
3. **Start the next session.** Its context opens with the new rules and a one-line notice of how many items changed since your last review.
4. **Review.** Open **Browse learnings** in `claudalyst`. [Confirm](#confirm) what is right, [correct](#correct) what is close, and [remove](#remove) what is wrong.

### The terminal app

On Home, `b` opens Browse, `r` opens Queue and runs, `s` opens Settings, `p` pauses or resumes learning in this repository, `l` learns from past sessions, and `q` returns to the shell. Press `?` on any screen for its keys. The header shows the installed version.

- **Browse learnings.** Find with `/`, filter with `f`, sort with `s`, and page with `[` and `]`. Space marks rows for bulk actions; Enter opens a learning with the words that taught it, where you edit or remove it. A learning new or changed since you last saw it is tagged `New` or `Changed`. The tag clears once its row has been on screen and you leave Browse, and your own confirm, edit, removal or restore never sets one. Home counts these learnings, as the session-start line does.
- **Queue and runs.** Waiting jobs and recent runs, refreshed every two seconds. Press `r` to run queued jobs now, or open a job to read its log.
- **Settings.** Every setting with its purpose. Press `/` to find one.

Anything you queue starts a background worker at once. Set `NO_COLOR=1` for monochrome.

### Review what it learned

Open a learning in **Browse learnings** to read it with the words that taught it, then act on it there. To act on several at once, mark them with Space and press Enter. Each action also has a command, and inside Claude Code `/claudalyst:learn` runs it for you.

#### Confirm

Press `c` on an unconfirmed learning. A confirmed item drops the note that tells each session it is not yet confirmed. From a shell: `claudalyst confirm ID...`, with the ids `claudalyst list` or `review` prints.

#### Correct

Press `e` to edit a learning's fields. From a shell, `claudalyst edit ID` prints its fields with their revision, and `claudalyst save ID --file PATH` saves the corrected copy. You can also edit a learned skill's folder in `.claude/skills/` directly; the `edits_confirm` [setting](#settings) decides what that edit does.

#### Remove

Press `d`, and answer once. A removed item is never learned again in that repository. From a shell, `claudalyst remove ID --repo R` does the same, with the repository id `claudalyst status` prints, and `claudalyst restore ID --repo R` brings it back. Without `--repo`, `remove` and `restore` act in every repository.

<details>
<summary><b>Cost</b></summary>

<br>

Every model call runs through your own `claude` login and counts toward your plan's usage. By default each account runs at most 60 background jobs per hour, and a backfill moves on in the hours you use Claude Code, as many as it needs. Parts of a session that cannot hold a lesson are skipped before any model call. A job stopped by the 5-hour or weekly limit is never dropped. That account's work waits for the reset time Claude Code reports. When Claude Code reports that extra usage is unavailable, or `credits` is `use`, the work may be tried again after an hour, by the next worker a session or `claudalyst run` starts, so a plan upgrade or an early reset is noticed. Work stopped at a usage limit, or held back by the hourly job limit, waits for your next session or `claudalyst run`, so a backfill does not run around the clock on its own; a worker a session started may still finish its queue after you close Claude Code. **Run** in **Queue and runs**, or `claudalyst run`, ends a usage-limit wait at once. Once your plan's limit is reached and Claude Code would bill extra usage, learning pauses after the first call billed to credits until that limit resets. Run does not end this pause, since each try would bill again; setting `credits` to `use` ends it and keeps learning on credits. Neither Run nor `use` ends a wait or pause the store could not record yet: the worker that met it keeps the account until the store takes it or it is over, unless its lock is taken over or the store is removed or replaced meanwhile, as then nothing is left for the hold to protect. **Queue and runs** shows the 5-hour and weekly use the last call reported.

</details>

## Several Claude Code accounts

Claudalyst works with every Claude Code configuration folder you use, such as a work account you start with `CLAUDE_CONFIG_DIR=~/.claude-work claude`. Each session is learned under the account that ran it, and each account's background jobs run on its own plan with its own hourly limit. Learnings are shared: there is one store per OS user.

From a terminal, `claudalyst` acts as the default account, `~/.claude`. Name another folder with `--dir`, before the command:

```sh
claudalyst --dir claude-work                  # the app, as ~/.claude-work
claudalyst --dir claude-work backfill         # learn from that account's past sessions here
claudalyst --dir ~/work/.claude update        # update the plugin in that folder
```

A bare name is a folder in your home, with or without its leading dot. A value with a slash is a path; one with a `..` part is refused. The bare-name expansion is `--dir` behavior only. `CLAUDE_CONFIG_DIR` must be an absolute path, so the equivalent of `--dir claude-work` is `CLAUDE_CONFIG_DIR="$HOME/.claude-work"`.

> [!WARNING]
> Without `--dir` or `CLAUDE_CONFIG_DIR`, `claudalyst` uses the default `~/.claude` for its backfills too: **Learn from past sessions** and `backfill` queue only that account's sessions and run them on its plan. To learn from your work account's past sessions, start it as `claudalyst --dir claude-work`.

## Settings

Five choices decide how far Claudalyst acts on its own and whether it spends credits. The first run of `claudalyst` asks them, and **Settings** changes them later. Until you choose, the defaults apply and each session start carries a one-line reminder.

| Setting | Default | Choices |
| --- | --- | --- |
| `shared_edits` | `local` | When you edit a learned skill that is also used elsewhere: `local` makes the edit a copy for this repository only; `global` changes the shared skill everywhere. |
| `edits_confirm` | `yes` | What an edit in a learned skill folder does: `yes` imports it as your confirmation; `no` imports it unconfirmed until you review it; `propose` holds it for you to accept or reject. |
| `personal_rules` | `hold` | When a rule about you applies everywhere: `hold` waits until you confirm it or a second repository shows the same lesson; `immediate` applies it at once, unconfirmed. |
| `git_exclude` | `on` | Whether Claudalyst adds the learned skill folders (`/.claude/skills/learned-*/`, or the pattern for your configured `prefix`, such as `/.claude/skills/team-*/`) to the repository's local `info/exclude`, so git does not show the learned skills. |
| `credits` | `pause` | What learning does once your plan's 5-hour or weekly limit is reached and Claude Code would bill extra usage: `pause` stops after the first call billed to credits until that limit resets; `use` keeps learning on credits and ends a pause. |

Models, efforts, budgets and the other keys are in **Settings** too, and in [DEV.md](DEV.md#configuration).

## Commands

Inside Claude Code, run `/claudalyst:learn` and say what you want; the skill runs these commands for you. From a shell, run `claudalyst` for the app, or `claudalyst <command>`:

| Command | What it does |
| --- | --- |
| `list`, `show ID` | List this repository's rules and skills, or read one. |
| `review` | Show what changed since the last review, with pending proposals. |
| `confirm ID...`, `remove ID... [--repo R]`, `restore ID... [--repo R]` | Confirm, remove or restore learnings. `--repo` keeps a removal to one repository; without it, it holds everywhere. |
| `capture [--hint TEXT]` | Queue the current session's recent part now, with a note on what to look at. |
| `backfill [--days N]` | Learn from this repository's sessions of the last 30 days, or N. |
| `queue`, `run` | Show your plan's usage, the queue and recent runs, or start queued jobs now, even during a usage-limit wait. |
| `pause`, `resume` | Stop or restart learning in this repository. |
| `config`, `config set KEY VALUE` | Show the settings or change one. |
| `update`, `uninstall` | Update or uninstall Claudalyst through Claude Code. |

Run `claudalyst --help` for every command, and `claudalyst help <command>` for one command's options. [DEV.md](DEV.md#commands) has the full reference.

## Updating and uninstalling

Run `claudalyst update` to update each install in its own scope. It sees one Claude Code configuration folder, so run `claudalyst --dir <folder> update` for each other folder that uses Claudalyst. Before updating across a store version, close the sessions and apps that use it, as [DEV.md](DEV.md#upgrading-and-rolling-back) describes; it also covers rolling back. An install from 0.1.0 has no `update` command: run the installer again. Updating a folder still on 0.2.0 from an older `claudalyst` command can leave that version's command, which has no `--dir`. If `--dir` stops working, write the current command again from a Claude Code folder on 0.3.0 or later: run `CLAUDE_CONFIG_DIR="$HOME/.claude-work" claudalyst launcher` with that folder's absolute path, or `sh "<plugin folder>/hooks/launch.sh" launcher` with that install's plugin folder. When the update reports `launcher-not-restored`, first make `~/.local/bin/claudalyst` readable and its folder writable again, or move the file aside if you cannot tell it is yours, then use the `sh` form: the command itself may not run until then. Plain `claudalyst launcher` uses `~/.claude`, which may have only an older version or none.

Run `claudalyst uninstall` to uninstall it. It asks once, keeps an install that a repository's shared settings declare, and keeps what Claudalyst learned so a reinstall picks it up. Add `--purge` to delete the learnings first. [DEV.md](DEV.md#uninstalling-by-hand) covers uninstalling by hand.

## Safety

- **Only your typed words count as evidence.** A lesson must cite a line you typed in that session, compared in code. Pastes, tool output, files and Claude's replies never count.
- **Scrubbed before any model sees it.** Secrets and home paths are removed from transcripts, and every item is scanned for them again before it is stored.
- **Model output is untrusted.** Every answer must match a strict schema and pass checks in code, or it is dropped, never repaired by guesswork.
- **Model calls run without tools,** in print mode, with MCP tools disallowed and no saved session.
- **Repositories are written narrowly.** Claudalyst writes only its own skill folders, `.claude/skills/learned-*/` with the default `prefix`, and, with `git_exclude` on, one line in the local `info/exclude`. It never follows a symbolic link and runs git read-only.
- **Your decisions hold.** A removal, a pause or an edit stays in force until you reverse it.

> [!NOTE]
> Nothing leaves your machine except the model calls made through your own `claude` login. Claudalyst has no server, no telemetry and no network code of its own.

[ARCHITECTURE.md](ARCHITECTURE.md#safety-guarantees) states every guarantee in full, and [SECURITY.md](SECURITY.md) covers the threat model and reporting a vulnerability.

## Known limits

- Linux and WSL only for now. macOS and native Windows are not verified yet.
- Lessons come from Claude Code sessions. Other tools' histories are not read.
- Code verifies that a correction quotes words you typed, but the rule's wording is the model's: it can say more than the quote does. Code cannot verify that a procedure is right. Review new items before you rely on them.
- Learning costs model usage on your plan. The pacing keeps it bounded, not free.

> [!WARNING]
> A learned item is a suggestion from your own history, not a verified fact. Unconfirmed items say so in every session. Claude is told to follow you and the repository when an item conflicts with either.

## Documentation

| Guide | Read it for |
| --- | --- |
| [Architecture](ARCHITECTURE.md) | How a session becomes a rule or a skill: capture, the worker, the pipeline, delivery, the store and every safety guarantee. |
| [Development](DEV.md) | Setting up, testing, trying a build, the full command and configuration reference, upgrading, uninstalling by hand and releasing. |
| [Contributing](CONTRIBUTING.md) | Reporting a bug, proposing a change, and how a pull request gets reviewed. |
| [Coding guidelines](CODING_GUIDELINES.md) | The rules the code follows: trust boundaries, portability, tests, types and writing style. |
| [Security policy](SECURITY.md) | The threat model, and how to report a vulnerability privately. |
| [The learn skill](skills/learn/SKILL.md) | What `/claudalyst:learn` does in a session. |

## License

MIT. Copyright (c) 2026 Catalyst. See [LICENSE](LICENSE).

<p>
  <a href="https://github.com/catanet"><img src="https://img.shields.io/badge/GitHub-catanet-C1121F?style=for-the-badge&labelColor=0B0B0B&logo=github&logoColor=white" height="22" alt="GitHub"/></a>
  <a href="mailto:catanet@pm.me"><img src="https://img.shields.io/badge/Contact-catanet%40pm.me-C1121F?style=for-the-badge&labelColor=0B0B0B&logo=protonmail&logoColor=white" height="22" alt="Contact"/></a>
  <a href="CONTRIBUTING.md"><img src="https://img.shields.io/badge/Guide-Contributing-C1121F?style=for-the-badge&labelColor=0B0B0B&logo=readthedocs&logoColor=white" height="22" alt="Contributing"/></a>
</p>

<p><sub><a href="#readme-top">Back to top</a></sub></p>
