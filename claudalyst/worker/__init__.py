"""The background worker: takes a slot, claims an account's jobs, runs each through the pipeline.

One worker runs per account and at most `max_workers` overall. A worker holds the account lock
and one slot lock while it claims and runs jobs, and refreshes both before each job and each
model call; it stops claiming when either is lost. A worker that keeps what the store refused
(`_keep_hold`) lets its slot go and holds only the account lock. Each run is recorded in the
database, and the hourly budget is checked and the run recorded in one transaction.

Retry policy (`handle_failure`): a usage limit requeues the job for the same account without
counting an attempt, due behind the account's wait once the store records it, or else carrying
the wait in its own `not_before` (`now + retry_after` or a backoff step, at most `PROBE_S` when
the refusing call ruled out extra usage), and a try whose hourly slot could not be reserved is
due again at the next try or the wait's reset, whichever is sooner. A transient failure of the
model call (no answer reached: connection, network or server-side errors, a timeout before any
output) is requeued the same way, up to `MAX_TRANSIENT` times per job; and so, with no bound, is
a segment job whose transcript cannot be measured now because its last record runs unfinished at
or past the scan cap while it is still being written (`transcript.UnfinishedRecord`): its range
waits, on the backoff steps, for that record to end or the file to sit idle
(`transcript.TAIL_IDLE_S`), is never dropped for it, and such a try, which never reaches the
model, takes no place in the hourly budget (`_give_back_place`). A segment job whose checkout is
missing (`pipeline.CheckoutMissing`: its folder is gone, or `pipeline.RepoMismatch`: it now
resolves to another repository, and no other recorded checkout is usable) waits the same way,
never reaching the model and taking no place in the budget, until it is `CHECKOUT_WAIT_S` old
(from `job.created`, judged by the worker's clock); after that it counts as any other failure. A
segment or fill job waits while its exclusion settings cannot be read. It keeps its budget place
only if it called the model. Other failures count an attempt and requeue. After `MAX_RETRIES`
retries the job is dropped. The backoff counter lives in the job's payload. A usage limit
applies to the whole account: it ends the loop and sets an account-wide cooldown (a `meta` key)
that every worker of the account checks before it claims. A transient failure ends the loop too.
The hourly budget counts distinct jobs, not model calls: a job that is retried keeps one run
row, which does not count against its own retry, and is claimed before the jobs that have no
place in the budget yet. A shrink report (a segment job whose range ends before it starts,
`_shrink_report`) makes no model call and records no run in any outcome: it takes no place in
the budget and leaves no receipt for its id, so the range a capture later queues under that id
runs, is recovered and is budgeted on its own.

After a segment job changes the store, the worker brings the repository's learned skill
folders up to date (`deliver`) before the job ends, so a skill learned at a compaction is
usable in the running session. A delivery that fails is logged and the job still succeeds.

A `merge` job (queued by upkeep or by a session start) runs `upkeep.process_merge` and follows
the same retry policy as a segment job. It counts against the hourly budget only when there is a
group to ask the model about; otherwise it is finished at once (`nothing-to-merge`).

A job waits (outcome `waiting-earlier`, no attempt counted) while an earlier range of the same
session is pending or running, or while a queue file that cannot be read may hold one and the
ledger, counting the skips it reaches (`db.ledger_reach`), does not reach the job's start; the
latter is logged as `job-waiting` with the reason `earlier-unreadable`, which Queue and `retry`
show as well. A job that runs anyway, as when a reschedule hid the earlier range from every
scan, commits the ledger only when it reaches the job's start, and otherwise records its range
as a skip the ledger crosses once the work before it commits, so the ledger never moves past a
range that was not read (`pipeline.process_job`). A job dropped after its retries commits the
ledger to its end when the ledger already reaches its start, and otherwise leaves its range as a
skip the ledger crosses once the work before it commits (a range queued before a ledger reset,
told by the generation the job carries, or by its first id for a job queued by 0.2.0,
changes neither); that and the run's outcome (a shrink report has no run) are recorded before
the job's last queue file is removed, and the next worker's recovery finishes a drop that was
interrupted.

Recovery keeps the outcome of work a job applied. The apply marks the job in its own transaction
(`db.mark_job_applied`: a segment's apply, the pipeline's ledger commit, a pause that stops a
segment job, with its skip, a merge's apply and judgment); a segment's apply marks only part of
a segment job, and the commit that ends the job marks all of it. The mark outlives a retry, and
the worker forgets it in the transaction that closes the run. A run recorded done stays done
(except a row that is no receipt, the one 0.2.0 writes for a shrink report that found no shrink,
`_legacy_shrink_run`, which counts as no run in every receipt check), and a marked job's run,
left open or marked for another try, is closed as done; a segment job dropped with only part of
its work applied keeps the reason `partially-applied`, so it counts in the hour and is still
listed as a failure. A marked merge, all or nothing, is not asked of the model again, and a
segment job marked complete (its range committed, or recorded as a skip behind earlier work or
after a pause) is closed as done without a model call; one marked only in part runs again. A job
that applied nothing is never recorded done because other work covered its range or its group
dissolved. Recovery drops it as usual; a claim finishes it without a model call (`already-done`,
`nothing-to-merge`), where a run its worker left open takes that outcome and a run that recorded
how its last attempt ended keeps it.

A worker started by hand claims an account's jobs only when its shell resolves to that
account (a scrubbed shell without the configuration variable resolves to none); a worker the
hook starts inherits the session's environment (`_account_problem`).

A worker stopped by the account's usage limit or credits pause records the account's wait (or
keeps the account until the store takes it, below) and exits; it starts nothing. The account's
queued work waits for the next session hook's worker, which honors the wait, takes the hourly
try when the `credits` setting allows one, and runs the queue once the wait is over; it also
takes up again a usage-limit wait an earlier version recorded whose adoption was cut short
(`_adopt_legacy_wait`), and recovers a claim a stopped worker left (`jobs.reclaim_stale`). Work
held back by the hourly budget or its own time waits for a session hook as well: a backfill
moves on while the person uses Claude Code, never through the night. A worker whose account
lock file locking keeps from it stops with `os-lock-failed` (the system refuses or cannot probe
its OS lock) or `lock-denied` (a lock file this user cannot open, kept as held), recorded from
the first time, for that account, for `status` and the Queue view until a worker takes that
lock again.

A credits pause, a usage-limit wait, or the usage-refusal mark of a try whose requeue failed,
that the store refuses after the worker's bounded retries, stays in the worker's memory
(`_UsageGuard`): the gate honors it, and the worker loop stops at it as at one on record
(`_UsageGuard.ahead`), and the worker then keeps only the account's lock, outside the store hold
and without its slot, so a purge is never blocked, whatever the `credits` setting. It retries
until the store takes everything (`_keep_hold`), letting go of a pause once it resets and of a
wait once both its reset and that of the older wait it replaced have passed (a job left at its
own deadline is made due behind the wait once it is recorded), and of marks about a week
(`MAX_DELAY_S`) after the first was held, when recovery may charge their jobs an attempt. A run
the person asks for ends only a wait the store records, matched by its reset and its refusal
time. The account lock carries an OS lock (`Lock(os_held=True)`), so where OS locks work a
live worker is never taken over for the age of its lock file: an OS lock that cannot be taken
refuses the lock, a lock file that cannot be probed counts as held unless its process is
positively gone, one this user cannot open counts as held, and a takeover holds an OS lock on
the stale file through its rename. Where OS locks are missing or unsupported, the lock file's
process on this host and its age alone decide. A commit that sets or extends a credits pause,
or records what the store refused earlier, reaches the disk before the worker lets its own copy
go (`_durable`). The keeper opens the store only while it is positively there, ignores a purge
marker past its age, and ends early only when its lock is another's or gone (a purge removes
`locks/` only after the database), the store is positively gone, or a store at its path is not
the one the worker opened (`guard._store_id`).
Recovery in any worker returns another account's stale job without an attempt while that
account's lock is live (`_free_on_recovery`). Once everything is recorded or over, the keeper
lets the account go and starts nothing.

Everything that is logged is a reason code, a job id or a count; no exception text is logged. A
failed model run adds the model executable's own codes for it (`_cli_codes`): its failure
subtype, exit code and API error status.
"""

from .common import (BACKOFF_S, MAX_RETRIES, MAX_TRANSIENT, COOLDOWN_KEY, USAGE_KEY, HOLD_KEY,
                     PROBE_KEY, HOLD_WRITE_TRIES, NO_RESET_HOLD_S, PROBE_S, HOUR_S, LOCK_STALE_S,
                     MIN_RECLAIM_MINUTES, STORE_BUSY_TIMEOUT_S, MAX_DELAY_S, WAIT_S, KEEP_PAUSE_S,
                     KEEP_PAUSE_MAX_S, LIMIT_REASONS, CHECKOUT_WAIT_S,
                     LockLost, Slot, _account_hash, _account_lock_path, acquire_slot,
                     _own_run_counted, _run_row, _shrink_report, _legacy_shrink_run,
                     _give_back_place, start_run, FINAL_OUTCOMES, PARTIAL_REASON, _run_outcome,
                     _close_applied_run, _close_moot_run, _finish_run, _retries, _transients,
                     _number, _store_state, _store_present, _account_problem,
                     OS_LOCK_KEY, LOCK_KEYS, note_os_lock, lock_problem, reclaim_age)
from .usage import (_cooldown_key, AccountWaiting, CreditsHeld, TryUnreserved, _meta_time,
                    cooldown_until, wait_seen, wait_shown,
                    _hold_key, credits_hold_until, _setting, _Wait,
                    _wait, snapshot, _durable, held_until, _probe_key,
                    _probe_record, _probe, _may_probe, usage_wait, wait_until, account_wait,
                    _set_usage_wait, _end_wait, end_wait, _reserve_try,
                    _usage_key, plan_usage, shown_usage, record_limits, _credits, _billed_until,
                    _refused_last, _legacy_wait, _adopt_legacy_wait, mirror_hold)
from .guard import _GuardedRunner, _UsageGuard, _keep_hold
from .failure import (_delay, _current_generation, _commit_dropped, _record_drop,
                      _free_on_recovery, _waits_for_checkout, handle_failure)
from .loop import (_already_done, _current_choices, _delivery, _cli_codes, _run_job, _open_store,
                   _loop, run_worker, _run_worker)
