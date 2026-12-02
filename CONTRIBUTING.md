# Contributing to Claudalyst

Thank you for helping. Claudalyst reads people's private sessions and writes into their repositories. A contribution is judged first on whether it keeps those promises, and only then on what it adds. This guide covers how to contribute; [CODING_GUIDELINES.md](CODING_GUIDELINES.md) covers how the code is written.

## Ways to help

- **Platform checks.** macOS and native Windows are not verified yet. Running a checklist under [`spikes/`](spikes/) on one of them and reporting the result is among the most useful contributions right now.
- **Bug reports.** See [Reporting a bug](#reporting-a-bug).
- **Fixes and features.** For anything larger than a small fix, open an issue first and describe the problem before the solution. A change to what is learned, what is written into repositories, or what reaches a model needs agreement on the design before code.
- **Documentation.** Corrections to the README, the learn skill or these guides are welcome.

Report security problems privately, as [SECURITY.md](SECURITY.md) describes. Never open a public issue for them.

## Reporting a bug

Include:

- your OS, Python version, SQLite version (`python3 -c 'import sqlite3; print(sqlite3.sqlite_version)'`) and Claude Code version;
- what you did, what you expected, and what happened;
- the output of `status`, with your home folder replaced by `~`;
- the relevant lines of `logs/claudalyst.log` from the store. Log lines hold reason codes, not transcript text.

> [!CAUTION]
> Never paste transcript content, learned rules or skills from private work, or the contents of `state.db` into an issue. If a bug only shows with your data, describe its shape (a paste inside an answer, a skill with three supporting files) or build a synthetic session that reproduces it.

## Development setup

The hooks and workers use the standard library. The interactive CLI ships pinned pure Python libraries and needs no install or build step.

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

1. **Use a separate Claude Code profile.** Start `claude` with its own configuration folder, for example `CLAUDE_CONFIG_DIR=~/.claude-dev claude`. Plugins are installed per configuration folder, so your everyday profile stays untouched.
2. **Use a separate store.** Set `CLAUDALYST_HOME=/tmp/claudalyst-dev` in that shell.
3. **Install from your clone:** `/plugin marketplace add /path/to/your/clone`, then `/plugin install claudalyst@claudalyst`.
4. **Work in a scratch repository**, not a real project.
5. **Watch what happens:** `status`, `review` and the store's `logs/claudalyst.log`.

Remove it afterward with `purge --yes` (it acts on the store `CLAUDALYST_HOME` names) and `/plugin uninstall claudalyst@claudalyst`.

## Project layout

| Area                      | Modules                                                                                                                                               |
| ------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| Entry points              | `hooks/launch.sh`, `hooks/run.py`, `claudalyst/hook.py`, `claudalyst/cli.py`, `claudalyst/worker.py`                                                  |
| Reading transcripts       | `transcript.py` (parser), `condense.py` (condenser and quote form), `census.py`, `scrub.py`                                                           |
| Deciding what to learn    | `gate.py`, `pipeline.py`, `prompts/`, `schemas.py`, `operations.py`, `validate.py`, `sharing.py`, `trigger.py`                                        |
| Storing                   | `db.py`, `items.py`, `apply.py`, `knowledge.py`, `review.py`, `upkeep.py`, `upkeep_due.py`                                                            |
| Writing into repositories | `deliver.py`, `sync.py`, `edits.py`, `materialized.py`, `safedir.py`, `skillfile.py`, `rules.py`                                                      |
| Running safely            | `jobs.py`, `locks.py`, `spawn.py`, `runner.py`, `accounts.py`, `identity.py`, `git.py`, `paths.py`, `config.py`, `log.py`, `fsutil.py`, `profile.py`  |
| In-session skill          | `skills/learn/SKILL.md`                                                                                                                               |
| Platform checks           | `spikes/`: what only a live session can confirm                                                                                                       |

Each module opens with a docstring that states what it guarantees. Read it before you change the module.

## Making a change

1. **Branch from `main`.** Keep one logical change per branch.
2. **Write the test first.** Watch it fail for the reason you expect, then make it pass. A bug fix starts with a test that reproduces the bug.
3. **Run the whole suite and Pyright** before you push.
4. **Update what a user sees.** If behavior visible to a person changes, update the README and `skills/learn/SKILL.md` in the same change. If an assumption about Claude Code itself changes (a hook payload, a transcript record, a print-mode flag), update the matching checklist in `spikes/`.
5. **Keep the prompts in step with the code.** A change to what the code accepts from a model must keep `claudalyst/prompts/*.md` saying the same thing, and the other way round.

### Commit messages

Use [Conventional Commits](https://www.conventionalcommits.org/), with the module as the scope:

```text
fix(sync): keep a user's edit when the store moved on
feat(cli): select a session with capture --session
test(transcript): cover a paste that closes inside another paste
```

The subject states the change in the imperative, under 72 characters. The body, when needed, says why the change was made, not what the diff shows.

## Pull requests

Open the pull request against `main`, and fill this in its description:

- **What and why.** The problem, and how the change solves it. Link the issue.
- **Trust boundaries touched.** Say whether the change touches transcript parsing, a model prompt or answer check, a write into a repository, git, the store's files, logging, or a hook. Say "none" if it touches none of them. Reviewers read these changes line by line.
- **How you tested it.** The new tests, and anything you checked by hand in a scratch profile.
- **Platforms.** Linux or WSL is the baseline. Say if you also ran it on macOS or Windows.

A pull request is ready for review when all of these hold:

- [ ] the suite passes on Python 3.9 and on a current Python;
- [ ] `npx --yes pyright@1.1.414` reports 0 errors;
- [ ] new behavior has tests that pin its invariants, and a fix has a test that failed before it;
- [ ] hook and worker imports stay within the standard library, and vendored UI updates include wheel hashes and license files;
- [ ] no file holds a personal name, a machine path, a real transcript line or a token-shaped literal;
- [ ] user-visible changes are reflected in the README and the learn skill.

The maintainer reviews every pull request and may ask for changes. Expect questions on any line that crosses a trust boundary; they are how the guarantees in the README stay true. The maintainer merges once the review is resolved.

## Licensing of contributions

Claudalyst is MIT-licensed. By opening a pull request, you agree that your contribution is licensed under the same terms, and that you have the right to contribute it.

## Conduct

Be direct, specific and kind. Critique code and ideas, never people. Assume good intent, and ask before you assume. Harassment, personal attacks and publishing anyone's private information are not tolerated, and the maintainer will remove such content and block its author. Report conduct problems privately to the maintainer at catanet@pm.me.
