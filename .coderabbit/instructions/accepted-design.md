---
id: accepted-design
name: Accepted design decisions
paths:
  - 'claudalyst/**'
  - 'hooks/**'
  - 'install.sh'
---

The owner accepted these behaviors by design. Do not report them as defects unless a change makes
them worse. Examples of worse: data loss, a write outside the stated boundary, the wrong account
billed, or a removed lesson coming back without the person acting.

**Simplified on purpose.** These mechanisms drew major findings in audit after audit and were
removed or narrowed instead of patched again. Do not suggest bringing them back; report a defect
in what replaced them.

- **Interrupted purge.** A store a session made again after a purge stopped between its database
  and `locks` is not marked again: the retry refuses with `purge-incomplete` until the person
  deletes that folder by hand. A retry removes from `locks` only files with Claudalyst's exact
  lock names.
- **Answered calls.** A call counts as answered (`CliRunner.answered`) only for a last result
  whose `is_error` is exactly false. A result without that flag may still give its answer, but
  never ends a usage-limit wait.
- **Shrink reports.** A shrink report records no run, and every segment job carries the ledger
  generation its range was measured under, so a job under a generated id is told stale after a
  reset like one under its own id (see the queue and run history entries below).
- **No sleeper.** The background waiter a worker left at a usage limit (the `wake` command and
  `worker --woken`) was removed after six audits in a row found majors in it, through three
  simplifications. After a usage limit or a credits pause, as in 0.2.0, the account's queued
  work waits for the next session hook, whose worker honors the wait, takes the hourly try when
  one is allowed, and runs the queue once the wait is over. Work queued during a long wait may
  sit until the person opens a session. Bringing back any background waiter, timer or retry
  loop is out of scope.

**Learning**

- **Evidence versus wording.** A lesson needs evidence in the person's typed words: a cited
  typed line, and for a correction a quote that code checks. The lesson's wording is the model's,
  and code does not prove it says only what the quote says. Items start unconfirmed.
- **Fuzzy matching.** Quotes match in a canonical form, so whitespace and Unicode normalization
  do not matter. A repository purpose is kept when 80% of its content words appear in the README
  opening. The rule-form check is structural only. A paraphrased lesson can escape a tombstone.

**User settings.** These five settings belong to the person, and their defaults are deliberate:

- `shared_edits`: `local` by default, or `global`.
- `edits_confirm`: `yes` by default, or `no` or `propose`.
- `personal_rules`: `hold` by default, or `immediate`.
- `git_exclude`: `on` by default. The one line appended to the git exclude file is required by the
  design.
- `credits`: `pause` by default, or `use`.

**Identity, files and the store**

- **Repository identity.** Remote ports are dropped. `origin` is trusted. Plain-folder identity
  is case-sensitive only on case-sensitive filesystems.
- **Account keys.** `--dir` refuses a value with a `..` part rather than resolving links. An
  account is keyed by the spelling of its configuration folder, so a link and its target are
  two accounts. An account taken from the folder a transcript sits under, in a scrubbed
  environment or not, gives its worker that folder as `CLAUDE_CONFIG_DIR`
  (`accounts.resolve_account`), so its calls, credits pause and usage-limit wait belong to one
  login. Native Windows paths in `--dir` are left for a later release.
- **Same-user processes.** A process already running as the user is out of scope. The
  check-then-act windows documented in `safedir.py` and `locks.py` are known.
- **Purge.** Purge removes the store's own subfolders recursively and keeps unknown top-level
  entries, and removes the `locks` folder only after the database is gone, so a keeper's
  account lock outlives a purge that stops earlier. A session after a purge stopped between
  the two makes the store again there without its marker, as the folder still held `locks`;
  the retry then refuses with `purge-incomplete` while any database remains, naming the folder
  for the user to delete by hand, and never reports `purged`. A retry removes from `locks`
  only files with the exact names Claudalyst gives its locks; any other file there, a lock's
  leftover side file included, holds the retry. Store permission repair is best effort. Known
  limits:
  - On a filesystem whose `flock` fails with anything but `EOPNOTSUPP` or `ENOTSUP`, purge
    always refuses as `store-busy` and the store is deleted by hand. Hooks and commands keep
    working there: an OS lock that cannot be checked counts as held only while a purge's
    exclusive lock file is present and its process may be live.
  - A learned folder whose `SKILL.md` no longer carries its id is tied to its row only by
    the folder's recorded identity (`st_dev`, `st_ino`). One with another identity (a copied
    checkout, a path another repository holds now, a filesystem remounted with another
    device number) is left with its rows, and purge names its checkout as skipped. An emptied
    folder whose row predates that record is left the same way.
  - Notices err toward naming too much. A checkout whose skills folder cannot be worked out
    at purge time (a transient error) is named as skipped, with its learned folders left for
    the user, rather than retried. A kept folder that is gone while its `.claude/skills`
    folder is another one now (moved, recloned, or deleted and made again) names its checkout
    as skipped.
  - A purge killed after the root of a linked store and its link went, but before it printed
    its lines, loses them: the record beside the real folder is not found through the gone
    link, and the retry answers `not-a-store`.

**Queue and retries**

- **The queue.** The queue is file-based, with deterministic job keys and `applied_segments` for
  idempotence. Small windows when scanning folders are accepted: the ledger never moves past a
  range a scan missed. A later part of a session waits while a job file that cannot be read may
  hold an earlier part and the ledger, counting recorded skips, does not reach its start,
  however long that file stays unreadable. A capture queues a segment job under its own id
  (`jobs.segment_job_id`), or under a generated one while a queue file is named for that id (a
  shrink report from the same offset, pending, claimed or being moved) or the queue folders
  cannot be read to rule one out (`jobs.id_taken`). Every segment job carries its ledger
  generation in its payload (`generation`), which every requeue, recovery and fresh id keeps,
  and that is what `pipeline.stale_generation` and the drop path read: only a job of the
  ledger's generation is run or kept, and a job file whose field is not a valid generation is
  set aside as bad. Only a job without it (queued by 0.2.0) is judged by the id it was first
  queued under (`jobs.first_id`, which a fresh id records). A capture stopped before it
  recorded its range is found by the next capture and by Resume under either id
  (`jobs.find_segment`, by session, offset and the generation it carries, or for a job without
  one by its first id), so no skip covers it and it is not queued again; a listed file that
  moves away before it is read leaves the lookup unchecked, so the skip waits for a later
  capture. The queue folders (`jobs/pending`, `jobs/running`) are the store's own: a link put
  in place of one is a change to the store by a process running as the person, out of scope
  (SECURITY.md), and every queue reader, recovery and the session start's check for queued
  work (`jobs.has_pending_file`, which also counts a claim left in `running/`) follow it alike.
- **Usage limits and credits.** A run the person asks for (`run`, `retry`, **Run**) ends the
  account's usage-limit wait on purpose: the request is the consent, and a limit still in force
  sets the wait again. With `credits` at `pause`, the call that reveals credit use has already
  been billed, so its answer is kept and the pause starts with the next call. The pause is a
  separate record that a run does not end; only switching `credits` to `use` does. A worker
  killed between a billed call and recording it cannot start the pause, and that includes a
  keeper killed while it holds a pause the store refused: once the store works again, the next
  worker may bill one more call in that window; a store that refuses the write is retried before
  the worker lets the account go, then the worker keeps the account locked, holding only that
  lock, until the store takes the pause or it is over, whatever the `credits` setting, which may
  be days while storage stays broken. A usage-limit wait, and the mark of a try whose requeue
  failed, are held the same way, the wait until the store takes it or both its reset and that of
  the older wait it replaced have passed, the mark until it is written or about a week
  (`MAX_DELAY_S`) has passed, after which recovery may charge its job one attempt; a job the
  refused wait left at its own deadline is held until it is made due behind the recorded wait,
  is gone from `pending/`, or reaches that deadline. A failed lock refresh or store hold, or a
  purge that gives up, does not end the hold; only its lock found another's or gone (purge
  removes `locks/` only after the database), the store positively gone, or a store at its path
  other than the one that refused (a random `store-id` in `meta`, given at worker start, or
  before the next model call when the store refused it then; a worker that could not give one
  writes into whatever store it finds) does. The keeper opens
  SQLite only on a positively present store. While a credits pause holds, the cooldown 0.2.0
  reads as its usage-limit wait is kept at least as late, so a 0.2.0 worker sharing the store
  makes no call in it, even after `credits` is switched to `use`; this version tells that
  cooldown from a usage-limit wait (`worker._mirrored`). A pause 0.3.0 recorded alone is
  mirrored when a worker's usage guard starts (`mirror_hold`), unless a 0.2.0 wait is still to
  be adopted. A 0.3.0 worker sharing the store may adopt that cooldown as a 0.2.0 wait, and the
  account then makes one call an hour until the pause ends under `use`; a 0.3.0 wait or Run
  may also clear it, letting 0.2.0 bill. The README asks to update every folder that shares the store, which closes both. A worker's
  account lock
  carries an OS lock (POSIX `flock`), so a live holder is never taken over for the age of its
  file (a machine asleep), only once its process ends: a hung worker blocks its account until it
  is stopped. Where OS locks are missing or unsupported (Windows, `EOPNOTSUPP`) the lock file
  alone decides: one whose process is gone on this host is taken over at once, otherwise by its
  age, and recovery in another account's worker then charges a stale job as usual. An account
  lock file this user can no longer open is kept as held, as its holder may still hold its OS
  lock: the account learns nothing until the person repairs the file, and `status` and Queue
  say so (`lock-denied`, from the first refusal, kept per account). No lock is made through a linked `locks` folder, and a process of the
  same user racing the store's own folders is out of scope. A late write of a report never replaces a newer one on record. A run
  ends only the refusal it was shown, matched by its reset and its time. Those times come from
  the wall clock: a clock stepped back between two refusals, or between a refusal and a run, is
  out of scope. A usage-limit wait is kept at account scope (its reset and an hourly try, judged
  under the `credits` setting of the moment and the refusing call's own `overageStatus`);
  refused jobs stay due behind it. When a later call of the same job is refused, the billed
  answer is lost with the job's progress: the promise is at most one billed call per limit
  window, not a kept answer. No `rate_limit_event` at all (an API key or an older client) means
  learning goes on; with `credits` at `pause` such a call never ends a usage-limit wait, and an
  event that leaves out whether it billed counts as billed. The CLI's stream-json output holds
  one message per line, as a JSON string carries no raw line feed: only a line that opens an
  object at its first column is read, and a message never spans lines. A whole JSON document, an
  array or a pretty-printed object on stdout is not that format and gives no answer; a stray
  line never hides the lines after it. With no reset time known, the pause lasts five hours. A
  worker stopped at the usage limit or a credits pause starts nothing: the account's work waits
  for the next session hook's worker (see "No sleeper" above). The plan usage comes only from
  Claude Code's own `rate_limit_event`; Claudalyst makes no network call of its own to learn it.
- **Output cap.** A model call that overflows the output cap and then stalls mid-line keeps
  its slot until the job's deadline, which ends it.
- **Retries.** A usage limit does not count as an attempt. A transient failure does not count,
  up to six times. A transcript whose last record runs unfinished at or past the scan cap
  while it is written never counts, as an attempt or in the hourly budget: its job waits on the
  backoff steps until the record ends or the transcript sits idle (see the scan cap in the
  accepted-pause instruction). Such a try gives its budget place back before it is requeued;
  when the store is busy at that moment, the try counts an attempt instead. A segment job
  whose checkout is missing (its folder gone or now another repository, and no other recorded
  checkout usable) waits the same way for up to seven days from its creation, then counts as
  any other failure.
  Any other failure is retried twice, then dropped, and the ledger is committed past it. There
  is no replay of failed ranges.
- **Run history and capture.** There is one run row per job, and none for a shrink report (a job
  that only checks whether a transcript shrank): it makes no model call, takes no budget place
  and leaves no receipt. A row 0.2.0 writes for a shrink report that found no shrink (done;
  applied 0, nothing 0, skipped exactly `no-new-data`) is no receipt in any check
  (`_legacy_shrink_run`), as a 0.2.0 copy may share the store; there is no schema change for it.
  A capture never queues a range under an id with a run on record: it takes a generated id, so
  a 0.2.0 worker that takes such a row as final never removes the range.
  Backfill orders sessions by file modification time. Bare `capture` picks the latest session of
  the repository on the shell's account, while the learn skill always passes `--session`.
- **Older versions sharing the store.** On a filesystem without hard links, `jobs._publish`
  renames with the system's no-replace rename (`fsutil.rename_noreplace`), so where the system
  offers one it never replaces a queue file; where it offers none, it checks and then renames
  over, as before. A 0.2.0 or 0.3.0 publisher, which always checks and then renames over, can
  still replace one this version wrote. A 0.3.0 `status` reads only the store-wide file-locking record
  and does not show a failure this version records per account. Both are accepted for a mixed-version store, which the README asks to avoid.
- **Pause.** The pause gate and its accepted limits are in the accepted-pause instruction
  (`.coderabbit/instructions/accepted-pause.md`).
- **Delivery and versions.** A failed delivery after a successful apply is retried at the next
  session start; it is not a job failure. Superseded versions live in the version history.

**Upkeep.** Merges do not combine complementary supporting files and do not add up the absorbed
items' counts.

**Terminal command and updates**

- **Which install runs.** The `claudalyst` launcher and `update` run only installs in the
  person's own Claude Code install record, from any marketplace that provides a plugin named
  `claudalyst`. Inside a project, its project or local install wins over the user install, as
  Claude Code runs that install's hooks there. The launcher refresh after `update` runs a user or
  managed install, or a project or local one only inside its project. A plugin's hooks already
  run with the person's access, so the command crosses no new trust boundary.
- **Installer reuse.** With a user install of `claudalyst@claudalyst` present, the installer
  updates it through its registered marketplace and does not compare that marketplace's source
  with the requested one. The source check guards a fresh install.
- **Updates are not transactional.** `update` applies Claude Code operations one at a time and
  stops at the first failure without undoing earlier ones. The README says to rerun it before
  opening a session.

The interactive app may load pinned, vendored UI libraries. Hooks and workers use only the standard library. A model-written rule has a title of at most 160 characters and 16 words, one imperative rule sentence up to 200 characters, and a reason up to 160 characters. Retry makes a pending job due now, with the earlier parts of its session, while preserving its attempts, and refuses while an earlier part waits under another account (`earlier-elsewhere`), whose jobs it leaves as they are; `run` makes every waiting job due the same way. Both end a usage-limit wait and leave a credits pause in force.
