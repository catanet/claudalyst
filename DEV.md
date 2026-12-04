<p>
  <a id="top"></a>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/dev-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/dev-light.svg">
    <img src="assets/dev-light.svg" alt="Claudalyst development: a terminal running the test suite and the type check" width="100%">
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

<p>
  <a href="#development-setup"><b>Setup</b></a> ·
  <a href="#trying-a-change-in-claude-code"><b>Try a change</b></a> ·
  <a href="#configuration"><b>Configuration</b></a> ·
  <a href="#commands"><b>Commands</b></a> ·
  <a href="#app-keys"><b>App keys</b></a> ·
  <a href="#upgrading-and-rolling-back"><b>Upgrading</b></a> ·
  <a href="#uninstalling-by-hand"><b>Uninstalling</b></a> ·
  <a href="#releasing"><b>Releasing</b></a>
</p>

The reference for working on Claudalyst and for running it beyond the defaults. [ARCHITECTURE.md](ARCHITECTURE.md) explains how it works, and [CONTRIBUTING.md](CONTRIBUTING.md) how a change gets reviewed.

## Development setup

The hooks and workers use the standard library. The terminal app ships pinned pure Python libraries in `claudalyst/vendor/`, so nothing needs installing or building.

```bash
git clone <your fork>
cd claudalyst
python3 -m unittest discover -s tests                   # the whole suite
python3 -m unittest tests.test_sync -v                  # one module
python3 -m unittest tests.test_sync.<Class>.<test> -v   # one test
npx --yes pyright@1.1.414                               # the type check (needs Node.js)
```

- **Python versions.** Python 3.9 is the oldest supported version and 3.11 the recommended one. Run the suite on 3.9 (for example `uv run --python 3.9 python -m unittest discover -s tests`) and on a current Python: a syntax or library feature newer than 3.9 fails there even when it passes on yours. CI runs 3.9 and the newest release.
- **Pyright.** The check runs in standard mode, configured in `pyrightconfig.json`. The version is pinned so every contributor and the editor's Pylance give the same result. It must report 0 errors.
- **Isolation.** The suite is sealed. It never touches your real store, your home folder, your Claude Code configuration or this repository's own `.git/`, and it never starts the real `claude`. A test that does any of these is a bug.

## Trying a change in Claude Code

Installing a development build makes it learn in every repository you open. Keep it away from your real work:

1. **Use a separate store, first.** Run `unset CLAUDALYST_HOME; dir="$(mktemp -d)" && case "$dir" in /*) export CLAUDALYST_HOME="$dir/store" ;; esac` before you start Claude Code or any `claudalyst` command. It exports nothing when `mktemp` fails or returns a relative path, which Claudalyst ignores in favor of your everyday store. A fresh private folder cannot be a leftover store or a link to your everyday one. Then run `printf '%s\n' "${CLAUDALYST_HOME:?}"`: if it fails, stop and fix that first, and run no `claudalyst` command, not even `status`, which opens your everyday store. Every profile shares the default store, so a separate profile alone does not keep learnings apart.
2. **Use a separate Claude Code profile.** In that shell, start `claude` with its own configuration folder, for example `CLAUDE_CONFIG_DIR=~/.claude-dev claude`. Plugins are installed per configuration folder, so your everyday profile stays untouched.
3. **Install from your clone:** `/plugin marketplace add /path/to/your/clone`, then `/plugin install claudalyst@claudalyst`.
4. **Work in a scratch repository**, not a real project.
5. **Watch what happens** with `claudalyst --dir claude-dev`, `status` and the store's `logs/claudalyst.log`.

A plugin installed from a local folder runs its hooks from that folder. The `claudalyst` command runs the copy Claude Code recorded at install time, so run `sh hooks/launch.sh` from your clone to try an app change before reinstalling. Remove the build afterward from the same shell, so `CLAUDALYST_HOME` still names that verified folder: run `sh hooks/launch.sh purge --yes` from your clone, which acts on the store it names, and `/plugin uninstall claudalyst@claudalyst`.

## Configuration

Claudalyst runs on built-in defaults. **Settings** in the app and `claudalyst config set KEY VALUE` change them; both write `config.json` in the store folder. Each key overrides one default, and a value of the wrong type or outside its range is ignored.

| Key | Default | Range | What it sets |
| --- | --- | --- | --- |
| `screen_model`, `screen_effort` | `sonnet`, `low` | | The model and effort that propose candidates. |
| `write_model`, `write_effort` | `opus`, `medium` | | The model and effort that write rules and skills. |
| `model_timeout_s` | `600` | 30 to 3600 | Seconds allowed per model call. |
| `hourly_job_budget` | `60` | 1 to 120 | Background jobs each account can start per hour. |
| `max_workers` | `2` | 1 to 2 | Workers at once, across accounts. |
| `reclaim_minutes` | `30` | 1 to 1440 | Minutes before a stale claimed job, or one whose requeue failed, is reclaimed. |
| `min_user_turns` | `3` | 0 to 20 | Typed turns a short part needs before it is screened. |
| `candidate_cap` | `5` | 1 to 5 | Candidate lessons per session part. |
| `candidates_elsewhere_max` | `20` | 0 to 20 | Related learnings from other repositories shown to the screen step. |
| `readme_chars` | `2000` | 0 to 2000 | Characters of the repository's README used as context. |
| `exclude_globs` | none | | Repository names or paths to skip, comma-separated. |
| `user_rule_budget`, `repo_rule_budget` | `4000`, `4000` | 1 to 8000 | Characters of rules printed at session start, per section. |
| `prefix` | `learned-` | | The folder prefix of learned skills. |
| `max_skills_per_repo` | `30` | 1 to 30 | Learned skills written into one repository. |
| `trigger_test` | `true` | | Whether a new skill's trigger is tested before it is stored. |
| `rule_stale_days` | `90` | 1 to 3650 | Days until a rule is flagged stale. |
| `confirmed_skill_stale_days`, `unconfirmed_skill_stale_days` | `90`, `30` | 1 to 3650 | Days until a skill is flagged stale. |
| `upkeep_interval_days` | `7` | 1 to 90 | Days between upkeep passes. |
| `shared_edits`, `edits_confirm`, `personal_rules`, `git_exclude`, `credits` | | | The five choices in the [README](README.md#settings). |

`claudalyst config --help` lists every key with its accepted values, including the nested `limits.NAME` sizes. These environment variables also apply:

| Variable | Effect |
| --- | --- |
| `CLAUDALYST_HOME` | Moves the store. A relative value is ignored. |
| `CLAUDALYST_DISABLE=1` | Switches every hook off. |
| `CLAUDE_CONFIG_DIR` | The Claude Code configuration folder, as `--dir` sets it. |
| `NO_COLOR=1` | Monochrome app. |

## Commands

From a shell, use `claudalyst <command>`, or `sh <plugin folder>/hooks/launch.sh <command>`. Put `--dir NAME` first to act as another Claude Code configuration folder: a bare name is `~/.NAME`, a value with a slash is a path, and one with a `..` part is refused. The launcher applies `--dir` itself, so it also reaches an account still on an older version. Without `--dir` or `CLAUDE_CONFIG_DIR`, every command, backfills included, acts as the default `~/.claude`. `claudalyst --help` lists the commands by task, and `claudalyst help <command>` shows one command's usage.

| Command | What it does |
| --- | --- |
| `list [--filter F] [--sort ORDER] [--page N] [--json]` | Browse this repository's rules and skills. Sort by `updated`, `scope`, `newest`, or `oldest`. Outside a repository, browse everywhere rules. |
| `show ID [--json]` | Read a learning, its scope and evidence dates. Open it in Browse to read the evidence. |
| `queue [--json]` | See the current account's plan usage, queue, wait reasons and recent runs. |
| `retry JOB_ID` | Make a pending job due now, with the earlier parts of its session, and start a worker. It refuses while an earlier part waits under another account (`earlier-elsewhere`). Attempts still apply; a usage-limit wait ends, and a limit still in force sets it again. A pause after a call billed to credits stays. |
| `run` | Make queued jobs due now and start a worker on your Claude plan. A usage-limit wait ends, and a limit still in force sets it again. A pause after a call billed to credits stays. |
| `review [--page N]` | Show what changed since the last review, grouped by repository, with pending proposals and the checkout each came from. It lists archived learnings too, which a repository's counts leave out. `--page` reaches older proposals. |
| `proposal ID` | Print the change a pending proposal would make, before you accept or reject it. |
| `confirm --all [--receipt R]`, `confirm ID...` | Mark items as confirmed. `--all` confirms only the items a review showed, at the revision it showed: the review whose receipt `R` it names, or the only review waiting. |
| `remove ID...`, `forget ID...` | Remove items and remember the removal. `--repo R` limits it to one repository. |
| `restore ID...` | Bring a removed item back. `--repo R` limits it to one repository. |
| `edit ID`, `save ID --file PATH` | Correct an item. `edit` prints its fields with a `revision`, and `save` takes the corrected fields back. |
| `capture [--session ID] [--hint TEXT]` | Queue a session's recent part now, with a note on what to look at. With `--session`, that session, refused when it is not this repository's on this account; without it, the most recently started session of this repository on the shell's account. |
| `init`, `config`, `config set KEY VALUE` | Show the setup choices or update a setting. Enter `exclude_globs` as a comma-separated list. |
| `accept ID`, `reject ID` | With `edits_confirm` set to `propose`: import a proposed folder edit, or drop it and restore the stored version at the next session start there. |
| `status` | Print counts per repository, recent runs and failures, sync conflicts, this account's plan usage and wait (`credits_paused` when it is the credits pause), this account's file-locking problem when there is one (`locking`), and where the files are, as JSON. |
| `pause`, `resume` | Stop or restart learning for the current repository or folder. Work written before the pause is still learned, except in the last few seconds before it, as each pause is widened by a few seconds at both edges, and except from a session that keeps writing during the pause when the store never recorded its start in this repository or the pause could not measure its transcript. An edit you make to a learned folder while paused is imported when you resume. |
| `backfill [--days N] [--session ID] [--no-worker]` | Queue this repository's sessions from the last 30 days (or N) on the current account, oldest first. `--no-worker` queues them for a later run. |
| `purge --yes` | Remove everything Claudalyst wrote (see [Uninstalling by hand](#uninstalling-by-hand)). The skill never offers it. |
| `version`, `--version` | Print the installed version. |
| `launcher` | Write the `claudalyst` command to `~/.local/bin`, and say how to add that folder to `PATH` when it is missing. |
| `update` | Update each install of Claudalyst through Claude Code, in its own scope, and refresh the `claudalyst` command. |
| `uninstall [--purge] [--yes]` | Uninstall Claudalyst from Claude Code and remove the `claudalyst` command. In a terminal it asks once; elsewhere it needs `--yes`. |

`worker --account KEY` and `upkeep --account KEY [--force]` are the background commands the hooks start; a worker started by hand claims only the jobs of the account its shell resolves to.

## App keys

Press `?` on any screen, or F1 in a text field, for the current view's keys. Letter keys work the same with Caps Lock on.

- **Home.** `b` opens Browse, `r` opens Queue and runs, `s` opens Settings, `p` pauses or resumes learning in this repository after one question, `l` learns from past sessions, and `q` returns to the shell.
- **Browse.** `/` finds learnings across all pages of the current filter, updating as you type; Enter returns focus to the results. `f` opens the filter panel: state, kind (rules or skills) and scope (this repository or everywhere), each with how many learnings it would leave. Space applies a choice while the panel stays open, Enter applies and closes, `x` clears every filter, and Esc closes the panel. `s` takes the next sort order, and `[` / `]` or PgUp / PgDn page. A page holds as many learnings as the terminal shows and refits when you resize it. Space marks a row, `a` toggles all marks on the page, and Enter opens bulk actions. Marks stay across pages, searches and sort orders; changing the filter clears them. `p` fills blank titles and descriptions, when the filter includes any.
- **Queue and runs.** The table refreshes every two seconds. `/` finds a job, Ctrl+R refreshes now, and `r` runs queued jobs now. Open a job and press `l` for its log, or `r` to run it now.
- **Settings and edits.** `/` finds a label, key, value or purpose. During setup and edits, Esc revisits the previous field with its draft intact. PgUp and PgDn scroll long previews, diffs and logs.

## Upgrading and rolling back

Before updating across a store version, close every Claude Code session and Claudalyst app that uses the store, and wait for workers, upkeep and other Claudalyst commands to finish. Copy the whole store to a private folder outside it, including `state.db`, any `state.db-wal` and `state.db-shm` files, and the entire `jobs/` folder, which keeps pending jobs with the database offsets that track them.

Run `claudalyst update` to update each install in its own scope. It sees the installs of one Claude Code configuration folder, so run `claudalyst --dir <folder> update` for each other folder that uses the store. If it reports a failed install, rerun it before opening a session: an install left on 0.1.0 cannot open a store that a newer install upgraded. The launcher in `~/.local/bin/claudalyst` reads the installation record each time it runs, and the update refreshes it when needed. Marketplace updates are manual unless you enable auto-update under Marketplaces in `/plugin`. While a folder still on 0.2.0 shares the store, its worker reads a credits pause as a usage-limit wait, so it makes no model call until the pause ends, even after `credits` is switched to `use`. A worker from a folder still on 0.3.0 may take such a pause for a usage-limit wait that 0.2.0 recorded, and then, after `credits` is switched to `use`, learning makes one model call an hour until the pause ends instead of running freely. Update every folder on 0.3.0 before you rely on that pause to hold back a folder still on 0.2.0: a 0.3.0 worker that records or ends a usage-limit wait, or a Run or Retry from 0.3.0, can clear the pause that 0.2.0 reads, and a 0.2.0 worker may then make a call billed to credits before the pause ends. On a filesystem without hard links, a 0.2.0 or 0.3.0 install sharing the queue checks that a queue file is absent and then renames over it, so it can still replace a job file that this version wrote in between; this version never replaces theirs where the system offers a no-replace rename. A 0.3.0 `status` or Queue and runs sharing the store reads only the store-wide record that 0.3.0 kept of a file-locking failure, so it does not show one that a newer worker met, which this version records for each account.

If the shell cannot find `claudalyst`, or `claudalyst update` prints a command list that ends with `purge --yes`, the install predates the update command. Run the installer again: it updates the user install and adds the command.

```sh
curl -fsSL https://github.com/catanet/claudalyst/releases/latest/download/install.sh | sh
```

The installer adds a user install where none exists, and `--version vX.Y.Z` pins a release on a new install. To keep a project or local install from 0.1.0 in its own scope, update it from its repository instead, with `CLAUDE_CONFIG_DIR` set when it lives in another configuration folder. Use `-s local` for a local install. The last line adds the `claudalyst` command; the plugin folder is the install's `installPath` in `claude plugin list --json`.

```sh
claude plugin marketplace update claudalyst
claude plugin update claudalyst@claudalyst -s project
sh "<plugin folder>/hooks/launch.sh" launcher
```

Run `claudalyst status` after updating to migrate an older store. A session that opens before migration finishes starts without learned rules and tells you whether it started a background worker. A session that ends during the upgrade is not learned automatically: run `claudalyst backfill --days 1` in its repository afterward. Migration from schema 10 saves a database copy in `archive/state-v10-<time>.db`, which contains only the database.

To roll back to 0.1.0, close the same sessions and apps and wait for writers to finish again. Run `claude plugin list` and note each Claudalyst install and its scope, from any marketplace: an install left on 0.2 would upgrade the restored store again. With the sessions still closed, uninstall any from another marketplace with `claude plugin uninstall claudalyst@<marketplace> -s <scope>`. Then pin this marketplace to the 0.1.0 release and reinstall the plugin in each scope it had. Removing the marketplace also uninstalls the plugins installed from it; learned rules stay. Repeat this in each configuration folder that uses the store, with `CLAUDE_CONFIG_DIR` set for it. 0.1.0 has no terminal command, so remove it too; the last lines remove it only when the launcher's own check takes it for Claudalyst's, run in isolated Python so every byte is compared: a regular file, not a link, whose first line is a shebang line that ends within its first 256 characters, and whose second line is Claudalyst's ownership marker.

```sh
claude plugin list
claude plugin marketplace remove claudalyst
claude plugin marketplace add catanet/claudalyst#v0.1.0
claude plugin install claudalyst@claudalyst -s user
f=~/.local/bin/claudalyst
python3 -I -c '
import os, stat, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
if not stat.S_ISREG(os.fstat(fd).st_mode): sys.exit(1)
handle = open(fd, encoding="utf-8", errors="replace")
first, second = handle.readline(256), handle.readline(256)
sys.exit(not (first.startswith("#!") and first.endswith("\n")
              and second.strip() == "# Claudalyst terminal launcher"))
' "$f" 2>/dev/null && rm "$f"
```

Reinstall a project or local install from its repository with `-s project` or `-s local` in place of `-s user`. Then move the upgraded store aside and put the complete pre-upgrade copy back at its original path before opening a session. Learnings and queued work resume from the snapshot.

## Uninstalling by hand

`claudalyst uninstall` asks once, then:

- uninstalls the plugin for your user and in each folder where you installed it only for yourself;
- keeps an install in a repository's shared settings, because it belongs to everyone who uses that repository, and names it so you can remove it there with `/plugin`;
- removes this repository's marketplace if the registered source matches and the inventory shows no plugin using it;
- keeps the launcher if the inventory still lists a Claudalyst install or you uninstall from another configuration folder. Otherwise it checks the launcher for Claudalyst's ownership marker before removing it. The inventory covers one configuration folder, so if another folder still has Claudalyst installed, add the command back from there with `sh "<plugin folder>/hooks/launch.sh" launcher`.

What Claudalyst learned stays, so a reinstall picks it up. Add `--purge` to delete it first, as `purge --yes` does below. To uninstall by hand instead:

1. **Optional:** run `claudalyst purge --yes` first.
   - **Which store it acts on:** the folder `CLAUDALYST_HOME` points to, or the default store folder. A relative `CLAUDALYST_HOME` is ignored, and the default location is used. Check that `status` shows the store you mean.
   - **When it refuses:** on a folder that is not a Claudalyst store, and while anything is using the store: a worker, upkeep, another command or a session start. Try again a moment later. On a filesystem whose file locking fails with an error, such as a network share without its lock service, it refuses every time with `store-busy`. Learning stops there too, because no worker can take its account's lock: `status` and **Queue and runs** say so (`os-lock-failed`). Move the store to a local filesystem with working file locks and point `CLAUDALYST_HOME` at it, or delete such a store and its learned skill folders by hand. A filesystem that reports file locking as not supported is purged as usual.
   - **Stores it never purges:** a store gets its marker file only when Claudalyst creates the folder or finds it empty. A store made before the marker existed, or a folder that already held other files, keeps working but is never purged automatically. Check such a folder and delete it by hand.
   - **What it removes:** the learned skill folders it wrote in every checkout it knows, then the store. When it empties the store folder but may not remove it, because the folder that holds it (or holds the link to it) does not allow that, or it is a mount point, the purge still finishes and names it on a `left ...` line after `purged`. Delete it by hand.
   - **What stays:** the line in each repository's `.git/info/exclude`, and a small lock folder named `.<store folder name>.lifetime` next to the store, which keeps concurrent commands safe. Both are harmless, and you can delete them by hand once no purge is left to finish.
   - **What it keeps:** a learned skill folder holding files or folders you changed or added after Claudalyst wrote it. That includes one whose `SKILL.md` no longer carries the id line Claudalyst wrote, unless it is known to be another folder than the one Claudalyst wrote: then its checkout is skipped instead (see **What it skips**). Purge keeps it, names it on a `kept ...` line after `purged`, and you delete it by hand. A learned skill folder you emptied completely is removed, unless an older version of Claudalyst wrote it, before Claudalyst recorded which folder it wrote: that folder stays, and its checkout is named on a `skipped ...` line.
   - **When a purge stops before it finishes** (incomplete or interrupted): run it again, even when only an empty store folder is left. The purge that finishes still names the folders it kept that are still there. Until then they are recorded in the store's database, and from just before that database goes, in the lock folder next to the store. A purge that stops after it removed the store's database also prints its `kept ...` and `skipped ...` lines itself, before `claudalyst: purge-incomplete`. Once the database is gone, the retry removes only Claudalyst's own folders that are empty, and its `locks` folder when it holds only files with the exact names Claudalyst gives its locks (a file a lock left beside one when it was stopped mid-way holds it, as any other file does), then the store folder if nothing else is in it. Your own files there stay. It does that only in the store folder the stopped purge was removing, which it knows by a mark the purge put on that folder (an extended attribute). When it cannot tell that the folder at the store's path now is that one, the retry touches nothing in it, names it on a `left ...` line, and finishes, unless a database is in it (see below). That is the case when the store was moved, or deleted and a new folder made there, when the store folder is a link whose folder the stopped purge had already removed, and on a file system that does not keep extended attributes. Delete the old store folder by hand, there or wherever it went. A folder that is a Claudalyst store again, because a session or a command made one at that path since, is different: `purge --yes` purges that store as it purges any store, keeping its changed folders and skipping its missing checkouts by the same rules, and also names the folders and checkouts the stopped purge kept and skipped. A session or command that runs before the retry while the stopped purge's `locks` folder is still there makes the store again without its marker, as the folder was not empty. The retry then finds a database it did not leave and refuses with `purge-incomplete`, names the folder on a `left ...` line and touches nothing in it; it does the same for a database in a folder it cannot identify. Delete that folder by hand, then run it again. When the stopped purge's folder was moved away first, nothing in it is touched and no line names it: delete it by hand where it went. When an entry there has one of Claudalyst's names but is not an empty folder, such as a `logs` folder with your files in it, it refuses with `purge-incomplete` and changes nothing: move them out, or delete that folder by hand, and run it again. It also refuses with `purge-incomplete` while the record in the lock folder cannot be read, and keeps that record. A folder put at a kept folder's path since then is not the one it kept, and it is left alone. When the checkout that held a kept folder was moved since, or another checkout now holds its path, that checkout is named on a `skipped ...` line instead. One case names nothing: when the store folder is a link, and a purge stopped after it removed both the folder the link points to and the link, before it printed its lines, the retry answers `not-a-store`. Its record is then still in the lock folder next to the folder the link pointed to, `.<that folder's name>.lifetime/purge-left.json`: delete the folders it lists by hand.
   - **What it skips:** a checkout, or its `.claude/skills` folder, that is missing at purge time (moved, renamed or unmounted). Also skipped is a checkout where a learned skill folder lacks the id line Claudalyst wrote and is not the folder Claudalyst wrote. This happens when another repository now holds the checkout's path, or when the folder was copied or made again. Purge still succeeds, names the checkout on a `skipped ...` line after `purged`, and you delete its learned skill folders in `.claude/skills` by hand where you find them. A checkout whose remote changed is purged as usual.
2. Run `/plugin uninstall claudalyst@claudalyst` in each Claude Code folder that has it. The launcher is shared by every folder, so delete `~/.local/bin/claudalyst` only when no other folder still has Claudalyst installed, and only when it is ours, by the launcher's own check run in isolated Python: a regular file, not a link, whose first line is a shebang line that ends within its first 256 characters, and whose second line is the marker.

   ```sh
   f=~/.local/bin/claudalyst
   python3 -I -c '
   import os, stat, sys
   fd = os.open(sys.argv[1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
   if not stat.S_ISREG(os.fstat(fd).st_mode): sys.exit(1)
   handle = open(fd, encoding="utf-8", errors="replace")
   first, second = handle.readline(256), handle.readline(256)
   sys.exit(not (first.startswith("#!") and first.endswith("\n")
                 and second.strip() == "# Claudalyst terminal launcher"))
   ' "$f" 2>/dev/null && rm "$f"
   ```

Uninstalling alone leaves the store and the learned skill folders in place.

## Vendored libraries

`claudalyst/vendor/` holds the terminal app's pinned libraries (rich, questionary, prompt-toolkit and their dependencies) with their licenses, pinned by digest in `VENDORED.json`. `python3 scripts/vendor.py` refreshes them from hash-checked wheels. An update includes the wheel hashes and license files, and only the interactive app may import them.

## README images

The hero images in `assets/` are drawn by hand. `assets/app-tour.svg` is recorded from the real app: `scripts/capture_app.py` builds a throwaway home with a demo repository and made-up learnings, opens a shell in a pseudo-terminal, types `claudalyst`, browses to a learning, and writes every screen with its timing into the SVG. Rerun it after a visible change to the app:

```sh
uv run --with pyte==0.8.2 python scripts/capture_app.py
```

## Releasing

1. Set the new version in `.claude-plugin/plugin.json` and in the README's version badge, in the change that ships it.
2. After it merges, create a draft GitHub release, not a prerelease, that targets that commit's full SHA (the default branch's tip when you run the workflow, so create the draft right before), with the tag `v` plus the version, for example `v0.3.0`. The notes stay short and name the major changes only.
3. Run `.github/workflows/release.yml` from the Actions tab on the default branch, with the draft's tag. It checks that the tag names the `plugin.json` version and that the draft targets the commit it runs on, checks `install.sh` with `sh -n`, attaches it with its SHA-256 and publishes the draft, so `releases/latest/download/install.sh` serves the new copy. Never publish the draft from the Releases page: nothing would attach the installer, and the release would lock without it. The repository's releases are immutable: once published, a release keeps its files and tag, so a mistake takes a new version.

Claude Code installs and updates by the `plugin.json` version, so a change that users must receive needs a version bump.

<p><sub><a href="#top">Back to top</a></sub></p>
