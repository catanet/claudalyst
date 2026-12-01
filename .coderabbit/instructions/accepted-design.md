---
id: accepted-design
name: Accepted design decisions
paths:
  - 'claudalyst/**'
  - 'hooks/**'
---

The owner accepted these behaviors by design. Do not report them as defects unless a change makes
them worse. Examples of worse: data loss, a write outside the stated boundary, the wrong account
billed, or a removed lesson coming back without the person acting.

**Learning**

- **Evidence versus wording.** A lesson needs evidence in the person's typed words: a cited
  typed line, and for a correction a quote that code checks. The lesson's wording is the model's,
  and code does not prove it says only what the quote says. Items start unconfirmed.
- **Fuzzy matching.** Quotes match in a canonical form, so whitespace and Unicode normalization
  do not matter. A repository purpose is kept when 80% of its content words appear in the README
  opening. The rule-form check is structural only. A paraphrased lesson can escape a tombstone.

**User settings.** These four settings belong to the person, and their defaults are deliberate:

- `shared_edits`: `local` by default, or `global`.
- `edits_confirm`: `yes` by default, or `no` or `propose`.
- `personal_rules`: `hold` by default, or `immediate`.
- `git_exclude`: `on` by default. The one line appended to the git exclude file is required by the
  design.

**Identity, files and the store**

- **Repository identity.** Remote ports are dropped. `origin` is trusted. Plain-folder identity
  is case-sensitive only on case-sensitive filesystems.
- **Same-user processes.** A process already running as the user is out of scope. The
  check-then-act windows documented in `safedir.py` and `locks.py` are known.
- **Purge.** Purge removes the store's own subfolders recursively and keeps unknown top-level
  entries. Store permission repair is best effort.

**Queue and retries**

- **The queue.** The queue is file-based, with deterministic job keys and `applied_segments` for
  idempotence. Small windows when scanning folders are accepted.
- **Retries.** A usage limit does not count as an attempt. A transient failure does not count,
  up to six times. Any other failure is retried twice, then dropped, and the ledger is committed
  past it. There is no replay of failed ranges.
- **Run history and capture.** There is one run row per job. Backfill orders sessions by file
  modification time. Bare `capture` picks the latest session of the repository on the shell's
  account, while the learn skill always passes `--session`.
- **Pause.** While paused, session work is skipped, but folder edits are imported at resume.
  Privacy comes first: a missed lesson is accepted, learning paused text is not. Known limits:
  - A session whose start was never recorded, or recorded another identity of its folder (before
    a remote was added, or while git was slow), is found at resume only in the account folders
    the store recorded and the shell's own. One that changed during the pause loses its text
    from before the pause.
  - A transcript replaced by a shorter file is not learned again below the paused stretch it
    reaches.
  - A transcript replaced during the pause is detected only by its size: a range queued before
    the replacement is read from the new file if the worker finds that file at least as long as
    what was queued.
  - A session whose transcript a resume cannot find or `stat` ends its paused period at its next
    measurement: what it writes between the resume and then is not learned. A transcript the
    pause could not measure loses its text from before the pause too, unless the resume finds it
    unchanged since the pause.
- **Delivery and versions.** A failed delivery after a successful apply is retried at the next
  session start; it is not a job failure. Superseded versions live in the version history.

**Upkeep.** Merges do not combine complementary supporting files and do not add up the absorbed
items' counts.
