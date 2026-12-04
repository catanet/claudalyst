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

The rules Claudalyst's code follows. Most protect one of its [safety guarantees](ARCHITECTURE.md#safety-guarantees); a pull request that breaks one needs a stronger reason than the promise. [DEV.md](DEV.md) has the setup, and [CONTRIBUTING.md](CONTRIBUTING.md) the review process.

## 1. Know which inputs you cannot trust

Every change states which of these inputs it touches.

| Input | Why it is untrusted | The rule |
| --- | --- | --- |
| **Transcripts** | They hold pastes, file contents, tool output, web pages and Claude's replies, any of which can pose as the person's words. | Only typed text can become a lesson. `transcript.py` decides what is typed, treating doubt as not typed; `condense.py` fences the rest. A quote passes only when `condense.quote_form(quote)` is a substring of the quote form of a typed line the candidate cites (`user_lines`), never of raw or condensed text as a whole. |
| **Model output** | The transcript it reads can steer a model. | Parse with `schemas.strict_loads`, check the schema, then check again in `validate.py`. A failing answer is dropped or sent back once for a rewrite, never repaired. A prompt is never the only place a rule is enforced. |
| **Repositories** | Anyone can author a cloned repository's files, links and git configuration. | Write only into the learned skill folders, through `safedir.Dir` (descriptor-relative, never following a link). A folder is ours only when a recorded row and the id in its `SKILL.md` agree. Run git only through `git.run_git`, whose `READ_COMMANDS` lists the exact read-only forms; a new form needs an entry and a test. The only write under `.git/` is the prefix's exclude line in `info/exclude`, refused when that file is a link. |
| **Other processes** | Sessions, accounts, workers, upkeep and the command line run at once. | See [Data and concurrency](#4-data-and-concurrency). |

## 2. Fail closed, and say why

- **Drop rather than guess.** Skip a malformed, ambiguous or oversized input and record a reason code. A missed lesson costs little; a planted one costs trust.
- **Hold every user decision.** A path that creates or changes an item checks tombstones and pause in the same transaction that writes.
- **Report reasons as fixed codes** (`store-busy`, `shared-elsewhere`), never free text built from input.

## 3. Hooks run inside someone's session

`hooks/run.py` and `claudalyst/hook.py` run on every session start, compaction and session end. They:

- never call a model and never block: each git call times out within a second, and a busy store skips the work;
- always exit 0 and print only the session-start context; errors go to the store's log;
- never import the runner, pipeline, worker or upkeep (a test enforces it);
- do nothing when `CLAUDALYST_DISABLE=1` or `CLAUDALYST_WORKER=1` is set.

## 4. Data and concurrency

- **Transactions.** Every multi-step store change, and every check with the write it guards, runs in one `db.transaction`.
- **Revisions.** `revision` changes on every write, `version` only on a content change. A writer passes the revision it read and, on `items.Conflict`, re-reads; it never overwrites blindly.
- **Locks and jobs.** Locks are `O_CREAT | O_EXCL` files; jobs move between queue folders by atomic rename. A crash at any point leaves a state the next run can finish or undo, shown by the crash tests.
- **Schema.** A shape change bumps `db.SCHEMA_VERSION` with a migration. Tables of a person's decisions are carried over; derived ones may be rebuilt.
- **Accounts.** A job's model calls run only with its own account's folder (`accounts.worker_env`), and a worker refuses a job it would bill to another (`worker._account_problem`). Learnings are shared across accounts; queues, budgets and cooldowns are not.

## 5. Privacy

- **The store is private:** folders 0700, files 0600, set at creation.
- **Logs hold reason codes, never content.** Log through `log.log`; never log transcript or item text, prompts, answers, environment variables or full paths.
- **Scrub before a model sees text** (`scrub.scrub`), and scan a stored item again as a whole.
- **No network code and no telemetry.** Model calls go through the person's own `claude` login, with no tools.

## 6. Portability

- Python 3.9 or newer, standard library only outside `claudalyst/app/`. No `match`, no runtime `X | Y` unions; Pyright targets 3.9 and reports them.
- `pathlib` for paths, `encoding="utf-8"` for text files, argument lists for `subprocess`, never `shell=True`.
- No `fork`. POSIX-only calls sit behind an `os.name` or `sys.platform` check. `fcntl` is used only by two locks, the store-lifetime lock in `lifetime.py` and `locks.Lock(os_held=True)`, each importing it locally and going without the OS lock only where locking is unsupported; their docstrings state the rules.
- `hooks/launch.sh` is POSIX `sh`. Tools in `scripts/` run only on a maintainer's machine.

## 7. Types

- Pyright in standard mode (`pyrightconfig.json`) reports 0 errors on `claudalyst`, `tests` and `hooks`.
- Fix types honestly: narrow `Optional` (in tests, `assert x is not None`), type test doubles, guard platform-only names.
- `# pyright: ignore[<rule>]` is a last resort, with the rule named and a reason on the same line. Never a bare `# type: ignore`, never a lower mode.

## 8. Tests

Tests use `unittest` in `tests/`, one file per module.

- **Write the test first.** A fix comes with a test that failed before it.
- **Pin invariants**: return codes, state transitions, security properties. Not wording, incidental counts or versions.
- **Keep each test small and fast**, well under 0.1 s. Show linear growth by counting work at two sizes, never by timing. No fuzz loops, large inputs or stress rounds.
- **Seal every test** with `tests/helpers.temp_env` or `stub_env`: a temporary home and store, and the stub `claude` from `tests/fixtures/bin/`. Use `ScriptedRunner` for model answers.
- **Keep test data synthetic.** Build sessions with `tests/fixtures/sessions.py`; assemble secret-shaped strings at runtime.
- **Patch a name where the code looks it up.** `tests/__init__.py` lets `mock.patch.object(cli, ...)` and `(worker, ...)` reach every part of those packages; patch a name a part imports from elsewhere with `tests.helpers.patch_shared`.
- **Make randomness deterministic**, and **test the product**, never a helper, fixture or constant.

## 9. Prompts are part of the contract

`claudalyst/prompts/*.md` say what the models produce, and `validate.py` decides what is accepted. Change both together, and cover a prompt's required sections with a structural test in `tests/test_prompts.py`, not its wording. Typed words reach a prompt only fenced and scrubbed.

## 10. The terminal app

- Only `claudalyst/app/` imports the vendored libraries (`tests/test_vendor.py`).
- A screen changes the store through the function its command uses.
- Asking is rare: pausing, learning from past sessions and removing ask once; an action that queues work starts a worker without asking.
- Every letter shortcut also answers to its capital.
- A failure reaches the screen as a sentence, through `explain.reason`.

## 11. Writing

- **Docs and comments describe the code as it is now**, briefly, without versions or history.
- **A module's docstring states its guarantees**; keep it true.
- **US English** (color, behavior, initialize, canceled). Do not rename an identifier only to change its spelling.
- **Every tracked file is public:** no personal or project names, machine paths or transcript content. The copyright line in `LICENSE` is the only name.
- **Write plainly** in anything a person reads: short sentences, concrete names.
- **Each doc has one reader.** The README serves people who use Claudalyst; SECURITY.md serves everyone; ARCHITECTURE.md explains how it works; CONTRIBUTING.md, DEV.md and this guide serve contributors. Put a fact in the one doc whose reader needs it and link to it from the others.
- **Keep docs laconic.** A new feature or setting adds the sentence its reader needs, not a section. What the CLI already prints (`--help`, `config --help`, reason codes) stays out of the docs.

<p><sub><a href="#top">Back to top</a></sub></p>
