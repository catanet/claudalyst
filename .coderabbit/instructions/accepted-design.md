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
  two accounts; the account a hook derives when its environment was not scrubbed
  (`accounts.resolve_account`) and native Windows paths in `--dir` are left for a later release.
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
  (`jobs.segment_job_id`), or under a generated one while that id is taken in `pending/` (a
  shrink report from the same offset). Every segment job carries its ledger generation in its
  payload (`generation`), which every requeue, recovery and fresh id keeps, and that is what
  `pipeline.stale_generation` and the drop path read; only a job without it (queued by 0.2.0) is
  judged by its id. A capture that took a generated id and was stopped before it recorded the
  range is not found by the next capture (`hook._published_through` follows own ids), so that
  range may be queued again or, by a skip recorded before the worker runs it, closed
  `already-done` unlearned; it needs that collision and a stop at that instant. The queue
  folders (`jobs/pending`, `jobs/running`) are the store's own: a link put in place of one is a
  change to the store by a process running as the person, out of scope (SECURITY.md), and every
  queue reader, recovery and the session start's check for queued work (`jobs.has_pending_file`,
  which also counts a claim left in `running/`) follow it alike.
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
  (`MAX_DELAY_S`) has passed, after which recovery may charge its job one attempt. A failed lock
  refresh or store hold, or a purge that gives up, does not end the hold; only its lock found
  another's or gone (purge removes `locks/` only after the database) or the store positively
  gone does. The keeper opens SQLite only on a positively present store. A worker's account lock
  carries an OS lock (POSIX `flock`), so a live holder is never taken over for the age of its
  file (a machine asleep), only once its process ends: a hung worker blocks its account until it
  is stopped. Where OS locks are missing or unsupported (Windows, `EOPNOTSUPP`) the lock file
  alone decides: one whose process is gone on this host is taken over at once, otherwise by its
  age, and recovery in another account's worker then charges a stale job as usual. No lock is
  made through a linked `locks` folder, and a process of the same user racing the store's own
  folders is out of scope. A late write of a report never replaces a newer one on record. A run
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
  backoff steps until the record ends or the transcript sits idle (see the scan cap under
  **Pause**). Such a try gives its budget place back before it is requeued; when the store is
  busy at that moment, the try counts an attempt instead. A segment job whose checkout is
  missing (its folder gone or now another repository, and no other recorded checkout usable)
  waits the same way for up to seven days from its creation, then counts as any other failure.
  Any other failure is retried twice, then dropped, and the ledger is committed past it. There
  is no replay of failed ranges.
- **Run history and capture.** There is one run row per job, and none for a shrink report (a job
  that only checks whether a transcript shrank): it makes no model call, takes no budget place
  and leaves no receipt. A row 0.2.0 writes for a shrink report that found no shrink (done;
  applied 0, nothing 0, skipped exactly `no-new-data`) is no receipt in any check
  (`_legacy_shrink_run`), as a 0.2.0 copy may share the store; there is no schema change for it.
  Backfill orders sessions by file modification time. Bare `capture` picks the latest session of
  the repository on the shell's account, while the learn skill always passes `--session`.
- **Pause.** While paused, session work is skipped, but folder edits are imported at resume.
  Privacy comes first: a missed lesson is accepted, learning paused text is not. The guarantee
  is the worker's pause gate. Each repository keeps a durable history of its pauses, and before
  a segment is read for anything, the worker drops every record timed inside a pause, open or
  closed, of the job's repository, of any repository its session was ever recorded under, or
  of a pause the session was seen taking part in: it started there or was captured there while
  paused, the pause looked at it, or the resume found it by the folder its transcript names
  first. Every other pause on record counts too for a record timed before the store first saw
  its session start, such as a copy that a resumed, forked or background session carries from
  another session with that session's time, and for every record of a session whose start was
  never recorded; such a session loses what it wrote during any repository's pause. A record
  is judged by every time that bears on it (a queued prompt's own time and those of the records
  it pairs with), and is dropped when a pause lies between them. Each pause is widened by a few
  seconds at both edges, and once one is on record, records without a readable time are
  dropped too: a time without seconds or without its offset from UTC is not readable. A store
  upgraded from before pauses were kept counts its whole past as paused, since it kept no pause
  that had ended. Pause and resume read their times under the
  store's write lock, and a pause ends only once the resume's commit is visible. The gate's
  limits: a resume stopped before it ends its pause leaves the pause open, so nothing is
  learned there until a later resume ends it (`status` shows the repository paused meanwhile); a
  queued prompt split across two jobs is paired only while its other half lies within the
  parser's look-back (`_LOOKBACK`) and pair window (`_PAIR_WINDOW`), so past that each half is
  judged by its own times; and the gate assumes the wall clock is not stepped back during a
  pause. The boot clock widens a closed pause for some such steps; otherwise only the offsets
  keep the records typed after one from a model. The offsets that pause and resume keep are a
  first defense; their limits cost lessons only:
  - A session whose start was never recorded, or recorded another identity of its folder
    (before a remote was added, or while git was slow), and that changed during the pause
    loses its text from before the pause.
  - A transcript replaced by a shorter file is not learned again below the paused stretch it
    reaches.
  - A session whose transcript a resume cannot find or `stat` ends its paused period at its next
    measurement: what it writes between the resume and then is not learned. A transcript the
    pause could not measure loses its text from before the pause too, unless the resume finds it
    unchanged since the pause.
  - A session tied to a pause in any of these ways loses what it wrote during the pause, in
    whichever repository it wrote it. One the resume finds by its first folder while it now
    runs in a checkout of the repository it is recorded under (a reused path) keeps its offsets
    there, so it loses only that.
  - A capture in an excluded repository, paused or not, by a hook or by `capture` (which is
    refused all the same), skips what the session wrote up to then. A record it finds
    unfinished, or a transcript it cannot measure (unreadable, missing, or as below), is marked
    as a resume marks one: the next measurement skips through the line holding the last byte the
    capture saw, or, with no size, through all it sees then, and so skips what a missing one
    gets meanwhile too. `capture` picks the session by repository, so it judges the folder the
    session runs in: the one its newest records name, or, when none of those can be read (each
    one longer than the line cap, together filling the stretch read for them), the one its first
    records name. It skips only when that folder is excluded, and from an excluded folder it is
    refused with nothing changed when the session runs in another, included checkout of the
    repository, or neither its newest nor its first records name a folder, or the folder is gone
    and judged included. A folder that is gone (a removed checkout) is judged without git by the
    exclude globs on it and on each folder above it, since its top folder can no longer be told,
    so a removed excluded checkout stays excluded; this may exclude more than git would have. A
    folder that exists but for which git gives no top folder (git failed or timed out, or the
    folder lies in no repository) is judged the same way. A pause, `backfill` or a session
    start's catch-up that judged a folder earlier in the same command or hook (its own folder
    included) reuses that judgment without the parent check, so a git timeout there can queue a
    job; the worker's own check then skips it. Every other path that
    picks sessions by repository judges them the same way: a session start's catch-up, a pause
    queueing what was written before it, and `backfill` treat a session that runs in an excluded
    folder as an excluded capture (what it wrote is skipped and an unfinished record marked,
    never queued), and the worker skips a job whose session runs in an excluded folder or that
    carries an excluded folder (`backfill` queues a session under the folder its first records
    name, so one that began in an excluded checkout is skipped too). A pause made from an
    excluded checkout queues a session whose newest records name an included checkout of the
    repository under that checkout, so its text from before the pause is kept; one whose newest
    records name no folder that can be read, or one that is gone or now resolves elsewhere, is
    left to the resume and, like the sessions in the first limit above, loses its text from
    before the pause when it writes during it. For this judgment a folder is resolved with git
    only when exclude globs are set, and at most once in a command, a hook or a job, which
    reuses a folder it resolved already (its own included); a pause resolves its sessions'
    folders before its write transaction, running git under it only for a folder a transcript
    named since. Exclusion is judged at each capture and when each job runs, not per
    record, so the promise that what was written while excluded is never learned holds up to the
    last capture made while excluded: what a session writes after that capture and before the
    exclusion ends is learned like any later text.
  - A scan for a line end reads at most `TAIL_SCAN_BYTES` (4 MiB, far above ordinary records) of
    a transcript: back from its end to measure it, and forward from the last byte a mark saw. A
    transcript whose last record runs unfinished at or past the cap (its last `TAIL_SCAN_BYTES`
    hold no line end) cannot be measured while that record is written and counts as unreadable
    meanwhile: a capture queues nothing (a paused repository still notes the session in its
    pause, and an excluded one marks it, so that record is skipped too), a resume marks the
    session as unmeasured, and a job whose shrink check cannot measure it waits without counting
    an attempt or taking a place in the hourly budget. A shrink check (a capture's against the
    offset it queues from, a job's against its range and what was queued) measures such a
    transcript all the same when no line end lies from that offset's last byte to where the
    capped scan began, since its complete size is then below the offset: it scans back past the
    cap, so a transcript replaced by a shorter file is seen as shorter before its unfinished
    record can end past the offset and hide the shrink (a capture declares it as a queued job,
    which does nothing if the worker first runs after that record ended past the offset). For a
    transcript that only grew, the offset's last byte is a line end, so ruling this out reads
    one byte. A worker that saw the shrink resets the ledger; when its measurement under the
    write lock cannot be made, the reset rolls back and a later try may miss the shrink. Once
    the transcript has gone `TAIL_IDLE_S` (five minutes) without a write, its writer stopped
    mid-record, and every measurement scans back past the cap to the last line end, reading the
    unfinished record each time; that record counts only once it ends. A modification time
    ahead of the clock counts as idle too, so a clock stepped back never holds a transcript
    unmeasured. A pause, a command
    with no time budget, always scans back to the last line end: it queues every record complete
    before the unfinished one and leaves that one to the resume, like any record begun before a
    pause (learned once it ends when the session did not run during the pause, skipped with the
    paused period otherwise). A marked line (a resume's, or an excluded capture's) whose end
    lies past what one forward scan reads from the last byte the mark saw holds back the lines
    after it: each capture moves the mark on by up to the cap and queues nothing, and the first
    one that reaches the line's end skips through it and queues what follows. Beyond what a
    pause or an exclusion skips, its text is only delayed: never learned early and never lost.

  A session belongs to the repositories it was recorded under or seen in. The gate does not
  resolve the folder each record names: a session of another repository whose working folder
  moves into the paused one and back, with no session start or capture there, is tied to the
  pause only once the resume finds it by its first folder, and never when that folder is
  elsewhere. A job of it that runs untied learns what it typed there as its own repository's.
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
  stops at the first failure without undoing earlier ones. DEV.md says to rerun it before
  opening a session.

The interactive app may load pinned, vendored UI libraries. Hooks and workers use only the standard library. A model-written rule has a title of at most 160 characters and 16 words, one imperative rule sentence up to 200 characters, and a reason up to 160 characters. Retry makes a pending job due now, with the earlier parts of its session, while preserving its attempts; `run` makes every waiting job due the same way. Both end a usage-limit wait and leave a credits pause in force.
