<p>
  <a id="readme-top"></a>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/hero-light.svg">
    <img src="assets/hero-light.svg" alt="Claudalyst: an open loop around a red point. A Claude Code plugin: you corrected Claude, the next session forgot, and now the correction comes back as a rule" width="100%">
  </picture>
</p>

<p>
  <a href="./README.md"><img src="https://img.shields.io/badge/Claudalyst-v0.3.3%20%C2%B7%20Claude%20Code%20plugin%20%C2%B7%20Python%203.9%2B%20%C2%B7%20Terminal%20app%20%C2%B7%20MIT-C1121F?style=for-the-badge&labelColor=0B0B0B" alt="Claudalyst v0.3.3 · Claude Code plugin · Python 3.9+ · Terminal app · MIT"></a>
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
  <a href="#updating-and-uninstalling"><b>Updating</b></a> ·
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

| Where sessions go wrong | What Claudalyst does |
| --- | --- |
| **The same correction, every week.** | A correction you type becomes one imperative rule with its reason, printed at the start of every later session in that repository. A rule about you applies everywhere once you confirm it, or once a second repository shows the same lesson. |
| **Hard-won procedures get lost.** | A procedure that took trial and error becomes a skill with *When to use*, *Steps*, *Pitfalls* and *Verification*, which Claude Code loads on demand. |
| **Notes pile up and crowd the context.** | Rules fit fixed budgets. A weekly upkeep merges near-duplicates, archives unconfirmed skills nobody loads, and flags stale items. |
| **Transcripts are untrusted input.** | A lesson must cite words you typed, checked in code. Pasted text, tool output, files and Claude's replies never count, however they are phrased. |
| **Lessons belong to one repository.** | Each lesson is filed under the repository Claude was working in when you taught it. Another repository adopts it only after its own sessions show the same lesson. |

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

**Where a lesson goes.** Each lesson is filed under the repository Claude was working in when you taught it, judged from the files it edited around your words. A lesson whose evidence spans several repositories stays with the folder the session started in.

**Workspaces.** A session that starts in a folder outside Git that holds repositories, such as `~/work` with `~/work/app` and `~/work/api`, also gets each repository's rules and skills. Browse there shows them all under **Multiple repositories**, and **Move to a repository** (`m`) moves a learning of the folder to the repository it is about.

[ARCHITECTURE.md](ARCHITECTURE.md) follows each step in detail.

## Install

Claudalyst is built and tested on Linux and WSL. It needs Claude Code, logged in; Python 3.9 or newer on `PATH` (3.11+ recommended); and Git.

**From a terminal.** The installer checks these, installs the plugin through Claude Code, and adds the `claudalyst` command to `~/.local/bin`:

```sh
curl -fsSL https://github.com/catanet/claudalyst/releases/latest/download/install.sh | sh
```

To read it first, download `install.sh` and `install.sh.sha256` from the [latest release](https://github.com/catanet/claudalyst/releases/latest), check it with `sha256sum -c install.sh.sha256`, then run `sh install.sh`.

**From Claude Code.** Add the marketplace, install the plugin, then add the terminal command:

```text
/plugin marketplace add catanet/claudalyst
/plugin install claudalyst@claudalyst
```

```sh
sh "<plugin folder>/hooks/launch.sh" launcher
```

Either way, start Claude Code, or run `/reload-plugins` in a running session. Learning starts with your next session.

> [!TIP]
> Claudalyst learns in every repository you open. Press `p` in the app, or run `claudalyst pause`, in one it should leave alone. `CLAUDALYST_DISABLE=1` switches off its hooks, the app and all learning; commands that change settings or remove learnings still run.

## First steps

1. **Finish setup.** Run `claudalyst` in your repository. The first run asks how far it may act on its own (see [Settings](#settings)) and offers to learn from your past sessions there.
2. **Work as usual.** Correct Claude in your own words when it gets something wrong. When something took several tries, say what finally worked.
3. **Start the next session.** Its context opens with the new rules and a one-line notice of how many items changed since your last review.
4. **Review.** Open **Browse learnings** in `claudalyst`. [Confirm](#confirm) what is right, [correct](#correct) what is close, and [remove](#remove) what is wrong.

### The terminal app

On Home, `b` opens Browse, `r` opens Queue and runs, `s` opens Settings, `p` pauses or resumes learning here, `l` learns from past sessions, and `q` quits. Press `?` on any screen for its keys. In menus, Right acts as Enter and Left as Esc. Set `NO_COLOR=1` for monochrome.

- **Browse learnings.** Find with `/`, filter with `f`, sort with `s`, page with `[` and `]`. Space marks rows for bulk actions; Enter opens a learning with the words that taught it. A learning new or changed since you last saw it is tagged `New` or `Changed`.
- **Queue and runs.** Waiting jobs and recent runs. `r` runs queued jobs now, `c` queues what the current session wrote since its last checkpoint, and opening a job shows its log.
- **Settings.** Every setting with its purpose. `/` finds one.

### Review what it learned

Open a learning in **Browse learnings** to read it with the words that taught it, then act on it there, or mark several with Space and press Enter. Each action also has a command, and inside Claude Code `/claudalyst:learn` runs it for you.

#### Confirm

Press `c`. A confirmed item drops the note that tells each session it is unconfirmed. From a shell: `claudalyst confirm ID...`.

#### Correct

Press `e` to edit its fields. From a shell: `claudalyst edit ID`, then `claudalyst save ID --file PATH`. You can also edit a learned skill's folder in `.claude/skills/` directly; `edits_confirm` decides what that edit does.

#### Remove

Press `d` and answer once. A removed item is never learned again in that repository. From a shell: `claudalyst remove ID --repo R`, and `restore` to bring it back; without `--repo`, both act in every repository.

<details>
<summary><b>Cost</b></summary>

<br>

Every model call runs through your own `claude` login and counts toward your plan. Parts of a session that cannot hold a lesson are skipped before any call, and each account starts at most 60 background jobs an hour. Work stopped by the 5-hour or weekly limit is never dropped: it waits for the reset, or for **Run** in **Queue and runs** (`claudalyst run`). Once Claude Code would bill extra usage, learning pauses after the first billed call until the limit resets, unless `credits` is `use`. **Queue and runs** shows the 5-hour and weekly use the last call reported.

</details>

## Several Claude Code accounts

Claudalyst works with every Claude Code configuration folder you use, such as a work account started with `CLAUDE_CONFIG_DIR=~/.claude-work claude`. Each session is learned under the account that ran it, on that account's plan. Learnings are shared: there is one store per OS user.

From a terminal, `claudalyst` acts as `~/.claude`. Name another folder with `--dir`, before the command:

```sh
claudalyst --dir claude-work                  # the app, as ~/.claude-work
claudalyst --dir claude-work backfill         # learn from that account's past sessions here
claudalyst --dir ~/work/.claude update        # update the plugin in that folder
```

A bare name is a folder in your home, with or without its leading dot; a value with a slash is a path. When Claudalyst is not turned on in that folder, the command offers to install it there.

> [!WARNING]
> Without `--dir`, **Learn from past sessions** and `backfill` queue only `~/.claude`'s sessions. For your work account's, start `claudalyst --dir claude-work`.

## Settings

Five choices decide how far Claudalyst acts on its own and whether it spends credits. The first run of `claudalyst` asks them, and **Settings** changes them later. Until you choose, the defaults apply and each session start carries a one-line reminder.

| Setting | Default | Choices |
| --- | --- | --- |
| `shared_edits` | `local` | When you edit a learned skill also used elsewhere: `local` makes a copy for this repository; `global` changes it everywhere. |
| `edits_confirm` | `yes` | What an edit in a learned skill folder does: `yes` imports it as your confirmation; `no` imports it unconfirmed; `propose` holds it for you to accept or reject. |
| `personal_rules` | `hold` | When a rule about you applies everywhere: `hold` waits for your confirmation or a second repository; `immediate` applies it at once, unconfirmed. |
| `git_exclude` | `on` | Whether learned skill folders are added to the repository's local `info/exclude`, so git does not show them. |
| `credits` | `pause` | Once your plan's limit is reached and Claude Code would bill extra usage: `pause` stops after the first billed call until the limit resets; `use` keeps learning on credits. |

Models, efforts, budgets and limits are in **Settings** too; `claudalyst config --help` lists every key with its accepted values. `CLAUDALYST_HOME` moves the store to another absolute path.

## Commands

Inside Claude Code, run `/claudalyst:learn` and say what you want. From a shell, run `claudalyst` for the app, or `claudalyst <command>`:

| Command | What it does |
| --- | --- |
| `list`, `show ID` | List this repository's rules and skills, or read one. |
| `review`, `proposal ID` | Show what changed since your last review, or what a pending proposal would change. |
| `confirm`, `remove`, `restore` | Confirm, remove or restore learnings by ID. |
| `edit ID`, `save ID --file PATH` | Print a learning's fields, then save the corrected copy. |
| `accept ID`, `reject ID` | With `edits_confirm` set to `propose`, take or drop an edit you made in a skill folder. |
| `capture [--hint TEXT]` | Queue the current session's recent part now. |
| `backfill [--days N]` | Learn from this repository's sessions of the last 30 days, or N. Claude Code deletes transcripts older than its `cleanupPeriodDays` (30 by default). |
| `queue`, `run`, `retry JOB_ID` | Show usage, the queue and recent runs, or start queued jobs now. |
| `pause`, `resume` | Stop or restart learning in this repository. |
| `status` | Counts per repository, recent failures and where the files are, as JSON. |
| `config`, `config set KEY VALUE` | Show the settings or change one. |
| `update`, `uninstall`, `purge --yes` | See [Updating and uninstalling](#updating-and-uninstalling). |

`claudalyst --help` lists every command, and `claudalyst help <command>` shows its options.

## Updating and uninstalling

**Update.** `claudalyst update` updates each install in its own scope; run `claudalyst --dir <folder> update` for each other Claude Code folder that uses Claudalyst, so no older install shares the store. If it reports a failed install, run it again before opening a session. An install from 0.1.0 has no `update`: run the installer again. Before updating, close the sessions and apps that use Claudalyst and copy the store folder (`claudalyst status` names it) somewhere private; to roll back, put that copy back and reinstall the older release.

**Uninstall.** `claudalyst uninstall` asks once, then removes the plugin, and the `claudalyst` command when no install is left. It keeps an install that a repository's shared settings declare, and keeps what Claudalyst learned for a reinstall; add `--purge` to delete that first. By hand: run `/plugin uninstall claudalyst@claudalyst` in each Claude Code folder, and delete `~/.local/bin/claudalyst` once no folder uses it.

**Purge.** `claudalyst purge --yes` removes the store and the learned skill folders it wrote. It keeps a folder you changed, skips a checkout that moved, and names each on a `kept` or `skipped` line, with a `left` line for anything it may not delete. If it stops before it finishes, run it again. The line in each repository's `.git/info/exclude` stays.

## Safety

- **Only your typed words count as evidence.** A lesson must cite a line you typed in that session, compared in code.
- **Scrubbed before any model sees it.** Secrets and home paths are removed from transcripts, and every item is scanned for them again before it is stored.
- **Model output is untrusted.** Every answer must match a strict schema and pass checks in code, or it is dropped.
- **Model calls run without tools,** in print mode, with no saved session.
- **Repositories are written narrowly.** Claudalyst writes only its own skill folders and, with `git_exclude` on, one line in `info/exclude`. It never follows a symbolic link and runs git read-only.
- **Your decisions hold.** A removal, a pause or an edit stays in force until you reverse it.

> [!NOTE]
> Nothing leaves your machine except the model calls made through your own `claude` login. Claudalyst has no server, no telemetry and no network code of its own.

[ARCHITECTURE.md](ARCHITECTURE.md#safety-guarantees) states every guarantee in full, and [SECURITY.md](SECURITY.md) covers the threat model and reporting a vulnerability.

## Known limits

- Linux and WSL only for now. macOS and native Windows are not verified yet.
- Lessons come from Claude Code sessions only.
- Code verifies that a correction quotes words you typed, but the rule's wording is the model's and can say more than the quote. Code cannot verify that a procedure is right.
- Learning costs model usage on your plan. The pacing keeps it bounded, not free.

> [!WARNING]
> A learned item is a suggestion from your own history, not a verified fact. Unconfirmed items say so in every session, and Claude is told to follow you and the repository when an item conflicts with either.

## Documentation

| Guide | Read it for |
| --- | --- |
| [Architecture](ARCHITECTURE.md) | How a session becomes a rule or a skill, and every safety guarantee. |
| [Security policy](SECURITY.md) | The threat model, and how to report a vulnerability. |
| [Contributing](CONTRIBUTING.md) | Reporting a bug and getting a change in. |
| [Development](DEV.md) | Setting up, testing, trying a change and releasing. |
| [Coding guidelines](CODING_GUIDELINES.md) | The rules the code follows. |
| [The learn skill](skills/learn/SKILL.md) | What `/claudalyst:learn` does in a session. |

## License

MIT. Copyright (c) 2026 Catalyst. See [LICENSE](LICENSE).

<p>
  <a href="https://github.com/catanet"><img src="https://img.shields.io/badge/GitHub-catanet-C1121F?style=for-the-badge&labelColor=0B0B0B&logo=github&logoColor=white" height="22" alt="GitHub"/></a>
  <a href="mailto:catanet@pm.me"><img src="https://img.shields.io/badge/Contact-catanet%40pm.me-C1121F?style=for-the-badge&labelColor=0B0B0B&logo=protonmail&logoColor=white" height="22" alt="Contact"/></a>
  <a href="CONTRIBUTING.md"><img src="https://img.shields.io/badge/Guide-Contributing-C1121F?style=for-the-badge&labelColor=0B0B0B&logo=readthedocs&logoColor=white" height="22" alt="Contributing"/></a>
</p>

<p><sub><a href="#readme-top">Back to top</a></sub></p>
