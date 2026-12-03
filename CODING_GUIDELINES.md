<p>
  <a id="top"></a>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/guidelines-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/guidelines-light.svg">
    <img src="assets/guidelines-light.svg" alt="Claudalyst coding guidelines: a checklist whose items are ticked in red one by one" width="100%">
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

These are the rules Claudalyst's code follows. Most of them protect one of its [safety guarantees](ARCHITECTURE.md#safety-guarantees). A pull request that breaks one needs a reason that is stronger than the promise. [CONTRIBUTING.md](CONTRIBUTING.md) covers how a change is reviewed, and [DEV.md](DEV.md) how to set up and run the checks.

## 1. Know which inputs you cannot trust

Claudalyst handles four kinds of input it does not control. Every change states which of them it touches.

| Input | Why it is untrusted | The rule |
| --- | --- | --- |
| **Transcripts** | They hold pasted text, file contents, tool output, web pages and Claude's replies. Any of them can carry instructions written to look like the person's words. | Only text the person typed can become a lesson. The parser (`transcript.py`) decides what is typed, and the condenser (`condense.py`) fences everything else. A quote passes only when `condense.quote_form(quote)` is a substring of the quote form of a typed line the candidate cites (`user_lines`). Never compare against raw transcript text, the condensed text as a whole, a paste, a tool error or a reply. When the parser is unsure whether text was typed, it treats the text as not typed. |
| **Model output** | A model can be steered by the transcript it reads. | Every answer is parsed with `schemas.strict_loads`, checked against its schema, then checked again in code (`validate.py`): quotes, sizes, forms, secrets, home paths, removals. An answer that fails is dropped or sent back once for a rewrite, never repaired by guesswork. A prompt is never the only place a rule is enforced. |
| **Repositories** | A repository can be cloned from anyone. Its files, links and git configuration can be hostile. | Writes go only into the learned skill folders, through `safedir.Dir`, which opens every path relative to a directory descriptor and never follows a symbolic link. A folder is ours only when a recorded row and the id in its `SKILL.md` agree. Git runs only through `git.run_git`, which accepts the exact read-only argument lists in `READ_COMMANDS`. A new read form needs a new entry and a test. The only write to git metadata is the exclude line for the configured skill prefix (`/.claude/skills/learned-*/` by default; `prefix=team-` writes `/.claude/skills/team-*/`), appended once to `info/exclude` and refused when that file is a link; nothing else under `.git/` is ever written. |
| **Other processes** | Several sessions, accounts, workers, the upkeep and the command line run at once. | See [Data and concurrency](#4-data-and-concurrency). |

## 2. Fail closed, and say why

- **Prefer dropping to guessing.** When an input is malformed, ambiguous or oversized, skip it and record a reason code. A missed lesson costs little; a wrong or planted one costs the person's trust.
- **Hold every user decision.** A removal (tombstone), a pause and an edit stay in force until the person reverses them. A new path that creates or changes an item must check tombstones and pause in the same transaction that writes.
- **Report reasons as codes.** Errors are short, fixed reason codes, such as `account-unknown`, `store-busy` or `shared-elsewhere`, never free text built from input.

## 3. Hooks run inside someone's session

`hooks/run.py` and `claudalyst/hook.py` run on every session start, compaction and session end. They:

- **never call a model and never block.** Git calls get a short timeout, at most one second each. Database access uses a short busy timeout and skips the work when the store is busy.
- **always exit 0, and print nothing except the session-start context.** Errors go to the store's log.
- **import nothing that pulls in the runner, the pipeline, the worker or the upkeep.** A test enforces this, because the import time is paid in every session.
- **do nothing at all** when `CLAUDALYST_DISABLE=1` is set, or when `CLAUDALYST_WORKER=1` marks the worker's own runs.

Keep their running time in mind: a hook's cost is paid on every session, by every user.

## 4. Data and concurrency

- **Transactions.** Every multi-step change to the store happens inside one `db.transaction`. A check and the write it guards share a transaction.
- **Revisions.** An item's `revision` changes on every write, and its `version` changes only when its content changes. A writer passes the revision it read. On `items.Conflict` it re-reads and retries, and never overwrites blindly.
- **Locks and jobs.** Locks are files created with `O_CREAT | O_EXCL`. Jobs move between queue folders by atomic rename, so each job has one owner. A crash at any point must leave a state the next run can finish or undo; the crash tests show it.
- **Schema.** A change to the database shape increments `db.SCHEMA_VERSION`, and `migrate` creates the new shape. Derived tables may be rebuilt; tables that hold a person's decisions must be carried over.
- **Accounts.** Every job carries the account it was captured under, and its model calls run only with that account's configuration folder (`accounts.worker_env`). A worker refuses a job its environment would bill to another account (`worker._account_problem`). A command acts as the shell's account (`accounts.shell_account`), which `--dir` or `CLAUDE_CONFIG_DIR` names. Learnings are shared across accounts; the queue, the hourly budget and the usage-limit cooldown are not.

## 5. Privacy

- **The store is private.** Its folders are created with mode 0700 and its files with 0600, with the mode given explicitly at creation.
- **Logs hold reason codes, never content.** Write them through `log.log`, which scrubs every value. Never log transcript text, item text, prompts, model answers, environment variables or full paths.
- **Scrub before a model sees text.** Secrets and home paths are removed by `scrub.scrub` before any text reaches a prompt. A stored item is scanned for them again as a whole: rule text and reason; skill description, body and every supporting file.
- **Send nothing anywhere else.** No network code, no telemetry. Model calls go through the person's own `claude` login, with no tools.

## 6. Portability

- Python 3.9 or newer is supported and 3.11 or newer is recommended; hooks, workers and tests use the standard library. Only the interactive app imports the pinned UI libraries in `claudalyst/vendor/`.
- No syntax or standard-library feature newer than 3.9: no `match`, and no `X | Y` unions evaluated at runtime. Use `typing.Optional`, `List` and `Dict`. Pyright targets 3.9, so it reports anything newer.
- Use `pathlib` for paths, and open text files with `encoding="utf-8"`.
- Run `subprocess` with argument lists, never `shell=True`.
- No `fork` and no `fcntl`. A POSIX-only call sits behind an `os.name == "nt"` or `sys.platform` check.
  - Two exceptions are approved. Each imports `fcntl` inside the function that needs it, and goes without the OS lock only where locking is unsupported (no `fcntl` module, or `EOPNOTSUPP` or `ENOTSUP`).
    - The store-lifetime lock in `lifetime.py` holds an `flock` for the whole life of a purge. Any other error counts as held: purge refuses, and an operation backs off while a purge's exclusive lock file is there and its process is not known to be gone.
    - `locks.Lock(os_held=True)`, used for a worker's account lock, holds an `flock` on its own lock file for the holder's life, taken through a writable descriptor. A live hold is honored until the holder lets go or its process ends, however old the file. Any other error refuses the acquisition. A lock file this user cannot open (`EACCES` or `EPERM`) is always kept as held, even when its process is gone, and reported as `lock-denied`; a probe that cannot tell for any other reason keeps a contender's lock unless its process is positively gone. A takeover holds an exclusive `flock` on the stale file through its rename and refuses on any error it cannot judge.
- The launcher, `hooks/launch.sh`, is POSIX `sh`, not Bash.
- Maintainer tools in `scripts/` run only on a maintainer's machine and never on a person's code path. `capture_app.py` needs Linux, for `pty`.

## 7. Types

- Pyright runs in standard mode (`pyrightconfig.json`) and must report 0 errors on the tree it checks: `claudalyst`, `tests` and `hooks`. Check with `npx --yes pyright@1.1.414`.
- Fix types honestly:
  - Narrow `Optional` values; in tests, write `assert x is not None`.
  - Type test doubles properly.
  - Guard platform-only names with checks Pyright understands.
- `# pyright: ignore[<rule>]` is a last resort. Name the rule and give a short reason on the same line. Never write a bare `# type: ignore`, and never lower the mode.

## 8. Tests

Tests use `unittest` and live in `tests/`. Each test file covers one module.

- **Write the test first.** A fix comes with a test that failed before it.
- **Pin invariants:** return codes, state transitions and security properties. Do not pin wording, incidental counts or versions. Assert membership, ordering, bounds and absence instead. A count that is itself the invariant stays exact: at most five candidates, zero forged lines.
- **Keep each test small and fast**, well under 0.1 s. Use a process spawn, a real timeout or a lock race only where the property itself needs one, and make it as small as possible. Show that something grows linearly by counting work at two sizes, never by timing it. Keep fuzz loops, large inputs and stress rounds out of the suite.
- **Seal every test from the machine.** Use `tests/helpers.temp_env` or `stub_env`: a temporary home, a temporary store, and the stub `claude` from `tests/fixtures/bin/` first on `PATH`. Never start the real `claude`, and never read or write the real store, the real home folder, or this repository's `.git/` or `.claude/`. Build a repository as plain files in a temporary folder. Use `tests.helpers.ScriptedRunner` for model answers.
- **Keep test data synthetic.** Build sessions with `tests/fixtures/sessions.py`. Assemble a secret-shaped string at runtime, by concatenation, so no token-shaped literal sits in a file.
- **Patch a name where the code looks it up.** `claudalyst/cli/` and `claudalyst/worker/` are packages split from single modules; `tests/__init__.py` makes `mock.patch.object(cli, ...)` or `(worker, ...)` reach every part that holds the name, as it did before the split. A name a part imports from elsewhere (`resolve_repo`, `time`) is not on the package and is refused there: patch it with `tests.helpers.patch_shared`, or patch the one part that calls it.
- **Make randomness deterministic.** Seed it, or inject the random source.
- **Test the product, not the tests.** Do not write a test that checks a helper, a fixture or a constant.

## 9. Prompts are part of the contract

`claudalyst/prompts/*.md` tell the models what to produce, and `validate.py` decides what is accepted. They must agree. When you change one, change the other in the same pull request. Cover the prompt with a structural test in `tests/test_prompts.py`: a required section or rule is present. Do not test exact wording. The person's typed words reach a prompt only in their fenced, scrubbed form.

## 10. The terminal app

- **Only `claudalyst/app/` imports the vendored libraries.** Hooks and the worker never do, and `tests/test_vendor.py` checks it.
- **A screen and its command agree.** A screen changes the store through the function its command uses (`cli`, `review`, `settings`) wherever one exists.
- **Asking is rare.** Pausing, learning from past sessions and removing ask once. An action that queues work starts a worker at once (`hook.spawn_worker`) without asking.
- **Keys are forgiving.** Every letter shortcut also answers to its capital, so Caps Lock never changes what a key does.
- **Failures read as reasons.** A reason code reaches the screen through `explain.reason`, as a plain sentence.

## 11. Writing

- **Comments and docs describe the code as it is now.** Keep them brief. Do not name versions or narrate history ("used to", "now also"); git keeps the history.
- **A module's docstring states its guarantees.** Keep it true when you change the module.
- **Use US English:** color, behavior, initialize, canceled. Do not rename an existing identifier just to change its spelling.
- **Treat every tracked file as public.** No personal or project names, no machine paths and no real transcript content in any tracked file. The copyright line in `LICENSE` is the only name.
- **Write plainly in text a person reads:** command output, the app's screens, the learn skill and the docs. Use short sentences and name concrete things.
- **Each doc has one reader.** The README is for people who use Claudalyst, ARCHITECTURE.md explains how it works, DEV.md holds the reference and the development setup, and CONTRIBUTING.md says how a change gets in. Put a fact in the one doc whose reader needs it, and link to it from the others.

<p><sub><a href="#top">Back to top</a></sub></p>
