"""The background worker: takes a slot, claims an account's jobs, runs each through the pipeline.

One worker runs per account and at most `max_workers` overall. A worker holds the account
lock and one slot lock for its whole life and refreshes both before each job and each model
call; it stops claiming when either is lost. Each run is recorded in the database, and the
hourly budget is checked and the run recorded in one transaction.

Retry policy (`handle_failure`): a usage limit requeues the job for the same account at
`not_before = now + retry_after` (or a backoff step) without counting an attempt; so does a
transient failure of the model call (no answer reached: connection, network or server-side
errors, a timeout before any output), up to `MAX_TRANSIENT` times per job; and so, with no
bound, does a segment job whose transcript cannot be measured now because its last record runs
unfinished at or past the scan cap while it is still being written
(`transcript.UnfinishedRecord`): its range waits, on the backoff steps, for that record to end
or the file to sit idle (`transcript.TAIL_IDLE_S`), is never dropped for it, and such a try,
which never reaches the model, takes no place in the hourly budget (`_give_back_place`). A
segment job whose checkout is missing (`pipeline.CheckoutMissing`: its folder is gone, or
`pipeline.RepoMismatch`: it now resolves to another repository, and no other recorded checkout
is usable) waits the same way, never reaching the model and taking no place in the budget,
until it is `CHECKOUT_WAIT_S` old (from `job.created`, judged by the worker's clock); after
that it counts as any other failure. A segment or fill job waits while its exclusion settings cannot
be read. It keeps its budget place only if it called the model. Other failures count an
attempt and requeue. After `MAX_RETRIES` retries the job is dropped. The backoff counter
lives in the job's payload. A usage limit applies to the whole account: it ends the loop and
sets an account-wide cooldown (a `meta` key) that every worker of the account checks before it
claims. A transient failure ends the loop too.
The hourly budget counts distinct jobs, not model calls: a job that is retried keeps one run
row, which does not count against its own retry, and is claimed before the jobs that have no
place in the budget yet.

After a segment job changes the store, the worker brings the repository's learned skill
folders up to date (`deliver`) before the job ends, so a skill learned at a compaction is
usable in the running session. A delivery that fails is logged and the job still succeeds.

A `merge` job (queued by upkeep or by a session start) runs `upkeep.process_merge` and follows
the same retry policy as a segment job. It counts against the hourly budget only when there is a
group to ask the model about; otherwise it is finished at once (`nothing-to-merge`).

A job waits (outcome `waiting-earlier`, no attempt counted) while an earlier range of the same
session is pending or running, so a later job never commits the ledger past it. A job dropped
after its retries commits the ledger to its end when the ledger already reaches its start, and
otherwise leaves its range as a skip the ledger crosses once the work before it commits (a
range queued before a ledger reset changes neither); that and the run's outcome are recorded
before the job's last queue file is removed, and the next worker's recovery finishes a drop
that was interrupted.

Recovery keeps the outcome of work a job applied. The apply marks the job in its own transaction
(`db.mark_job_applied`: a segment's apply, the pipeline's ledger commit, a merge's apply and
judgment); a segment's apply marks only part of a segment job, and the commit that ends the job
marks all of it. The mark outlives a retry, and the worker forgets it in the transaction that
closes the run. A run recorded done stays done, and a marked job's run, left open or marked for
another try, is closed as done; a segment job dropped with only part of its work applied keeps
the reason `partially-applied`, so it counts in the hour and is still listed as a failure. A
marked merge, all or nothing, is not asked of the model again. A job that applied nothing is
never recorded done because other work covered its range or its group dissolved. Recovery
drops it as usual; a claim finishes it without a model call (`already-done`,
`nothing-to-merge`), where a run its worker left open takes that outcome and a run that
recorded how its last attempt ended keeps it.

A worker started by hand claims an account's jobs only when its shell resolves to that
account (a scrubbed shell without the configuration variable resolves to none); a worker the
hook starts inherits the session's environment (`_account_problem`).

Everything that is logged is a reason code, a job id or a count; no exception text is logged. A
failed model run adds the model executable's own codes for it (`_cli_codes`): its failure
subtype, exit code and API error status.
"""

import hashlib
import json
from collections import Counter
import math
import os
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Dict, Mapping, Optional

from . import accounts, db, deliver, jobs, lifetime, pipeline, polish, upkeep
from .config import CHOICES, Config, ConfigUnreadable, load_config
from .identity import Repo
from .locks import Lock
from .log import log
from .paths import StorePaths, ensure_dirs, home_from_env
from .runner import (MAX_RETRY_AFTER, MIN_RETRY_AFTER, CliRunner, ModelRunner, RunnerError,
                     TransientError, UsageLimitError)
from .transcript import UnfinishedRecord

BACKOFF_S = (900, 1800, 3600, 7200)
MAX_RETRIES = 2
MAX_TRANSIENT = 6  # requeues of one job for transient failures before one counts an attempt
COOLDOWN_KEY = "usage-limited:"  # meta key prefix; the account hash follows
HOUR_S = 3600.0

# The lock window is at least this and three model timeouts; a worker that died on this host
# is detected by its pid at once.
LOCK_STALE_S = 1200.0
MIN_RECLAIM_MINUTES = 30
STORE_BUSY_TIMEOUT_S = 30.0
# A requeue never asks for more than the queue accepts (jobs caps not_before at one day).
MAX_DELAY_S = min(MAX_RETRY_AFTER, jobs.MAX_NOT_BEFORE_AHEAD_S)
WAIT_S = 60.0  # how long a job waits for an earlier range of its session
# How long after its creation a segment job waits, without counting attempts, for its checkout.
CHECKOUT_WAIT_S = 7 * 24 * 3600.0


class LockLost(RunnerError):
    """The worker's lock was taken over while a job ran."""


@dataclass
class Slot:
    """The two locks a worker holds: its account's and one of the machine-wide slots."""
    account_lock: Lock
    slot_lock: Lock

    def refresh(self) -> bool:
        """Refresh both locks; False when either is no longer this worker's."""
        account_ok = self.account_lock.refresh()
        slot_ok = self.slot_lock.refresh()
        return account_ok and slot_ok

    def release(self) -> None:
        self.slot_lock.release()
        self.account_lock.release()


def _account_hash(account: str) -> str:
    """A short name for the account, hashed over its filesystem bytes, so a configuration
    folder whose name is not valid UTF-8 has one too."""
    return hashlib.sha256(os.fsencode(account)).hexdigest()[:16]


def acquire_slot(paths: StorePaths, account: str, max_workers: int,
                 stale_after_s: float = LOCK_STALE_S) -> Optional[Slot]:
    """The account lock, then the first free slot; None when either is not available."""
    paths.locks.mkdir(parents=True, exist_ok=True)
    account_lock = Lock(paths.locks / ("account-%s.lock" % _account_hash(account)),
                        stale_after_s)
    if not account_lock.acquire():
        return None
    for i in range(max_workers):
        slot_lock = Lock(paths.locks / ("slot-%d.lock" % i), stale_after_s)
        if slot_lock.acquire():
            return Slot(account_lock, slot_lock)
    account_lock.release()
    return None


def _own_run_counted(conn: sqlite3.Connection, job_id: str, account: str,
                     since: float) -> bool:
    """True when `db.runs_since(conn, account, since)` counts the job's own run row."""
    row = conn.execute("SELECT account, started, outcome FROM runs WHERE job_id = ?",
                       (job_id,)).fetchone()
    return (row is not None and row["account"] == db.account_value(account)
            and row["started"] is not None and row["started"] >= since
            and row["outcome"] != "dropped")


def _run_row(conn: sqlite3.Connection, job_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM runs WHERE job_id = ?", (job_id,)).fetchone()


def _give_back_place(conn: sqlite3.Connection, job_id: str,
                     before: Optional[sqlite3.Row]) -> None:
    """Put the job's run row back as it was before `start_run` (`before`; None: it had none),
    for a try that never reached the model: its transcript could not be measured yet
    (`transcript.UnfinishedRecord`) or its checkout is missing (`_waits_for_checkout`), both
    raised before the pipeline changes anything. So the try takes no place in the hourly
    budget, while a place an earlier try of the job took stays."""
    with db.transaction(conn):
        if before is None:
            conn.execute("DELETE FROM runs WHERE job_id = ?", (job_id,))
        else:
            conn.execute("UPDATE runs SET account = ?, repo_id = ?, started = ?, finished = ?, "
                         "outcome = ?, reason = ?, code = ?, exit_code = ?, api_status = ?, "
                         "summary = ? WHERE job_id = ?",
                         (before["account"], before["repo_id"], before["started"],
                          before["finished"], before["outcome"], before["reason"], before["code"],
                          before["exit_code"], before["api_status"], before["summary"], job_id))


def start_run(conn: sqlite3.Connection, job: jobs.Job, account: str, budget: int,
              now: float) -> bool:
    """Record the run unless the account has used its hourly budget; check and record are
    one transaction, so two workers cannot both take the last place. A retried job's own run
    row is not counted against it: the row is reused, so the job keeps its place. The row
    starts afresh; the job's applied mark (`db.job_applied`) is kept, as an earlier attempt's
    work stays applied (job ids are not reused)."""
    since = now - HOUR_S
    with db.transaction(conn):
        used = db.runs_since(conn, account, since)
        if _own_run_counted(conn, job.id, account, since):
            used -= 1
        if used >= budget:
            return False
        db.run_started(conn, job.id, account, job.repo_id, now, json.dumps({"kind": job.kind}))
    return True


FINAL_OUTCOMES = ("done", "dropped")  # a run's outcome that no later step changes
# The reason of a done run whose job applied some of its segments and was then dropped.
PARTIAL_REASON = "partially-applied"


def _run_outcome(conn: sqlite3.Connection, job_id: str) -> Optional[str]:
    """The outcome on record for the job's run: None without a run row, "" while it is open
    (started and not finished)."""
    row = conn.execute("SELECT finished, outcome FROM runs WHERE job_id = ?",
                       (job_id,)).fetchone()
    if row is None:
        return None
    return (row["outcome"] or "") if row["finished"] is not None else ""


def _close_applied_run(conn: sqlite3.Connection, job: jobs.Job, now: float,
                       partial: Optional[str] = None) -> bool:
    """When the job applied its own work (`db.job_applied`), record its run as done and forget
    the mark, in one transaction, and return True: a run left unfinished (its worker stopped
    after the apply) or marked for another try (a write after the apply failed). With
    `partial`, a job that applied only part of its work (`db.job_applied_in_part`) keeps it as
    the run's reason, so it is still listed as a failure. A final outcome (`FINAL_OUTCOMES`)
    is kept. False, with nothing written, for a job that applied nothing, whatever other work
    did since."""
    with db.transaction(conn):
        if not db.job_applied(conn, job.id):
            return False
        if _run_outcome(conn, job.id) not in FINAL_OUTCOMES:
            reason = partial if db.job_applied_in_part(conn, job.id) else None
            db.run_closed(conn, job.id, job.account, job.repo_id, job.created, "done", reason,
                          now, json.dumps({"kind": job.kind}))
        db.forget_job_applied(conn, job.id)
    return True


def _close_moot_run(conn: sqlite3.Connection, job: jobs.Job, outcome: str, now: float) -> None:
    """Close the run of a job finished without a model call (`already-done`,
    `nothing-to-merge`): as done when the job applied its own work (`_close_applied_run`);
    otherwise a run its worker left open takes `outcome`, and a run that recorded how its last
    attempt ended keeps it."""
    with db.transaction(conn):
        if not _close_applied_run(conn, job, now):
            conn.execute("UPDATE runs SET finished = ?, outcome = ?, reason = NULL "
                         "WHERE job_id = ? AND finished IS NULL", (now, outcome, job.id))


def _finish_run(conn: sqlite3.Connection, job_id: str, outcome: str, reason: Optional[str],
                at: float, failure: Optional[RunnerError] = None) -> None:
    """`db.run_finished`, keeping a final outcome already on record: a job recorded done, or
    decided dropped, is not relabeled by a later step of the same claim."""
    with db.transaction(conn):
        if _run_outcome(conn, job_id) not in FINAL_OUTCOMES:
            db.run_finished(conn, job_id, outcome, reason, at, failure.code if failure else None,
                            failure.exit if failure else None, failure.status if failure else None)


def _retries(job: jobs.Job) -> int:
    value = job.payload.get("retries", 0)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _transients(job: jobs.Job) -> int:
    value = job.payload.get("transient", 0)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _cooldown_key(account: str) -> str:
    return COOLDOWN_KEY + _account_hash(account)


def _cooling_down(conn: sqlite3.Connection, account: str, now: float) -> bool:
    """True while a usage limit reported for the account has not yet reset."""
    try:
        until = float(db.meta_get(conn, _cooldown_key(account)) or "")
    except ValueError:
        return False
    return now < until


def _delay(exc: Exception, retries: int) -> float:
    """Seconds until the job may run again: the reported reset time, clamped, when there is
    one; otherwise the backoff step for this many earlier retries."""
    reported = getattr(exc, "retry_after", None) if isinstance(exc, UsageLimitError) else None
    if (isinstance(reported, (int, float)) and not isinstance(reported, bool)
            and math.isfinite(reported) and reported > 0):
        return min(max(float(reported), MIN_RETRY_AFTER), MAX_DELAY_S)
    return float(BACKOFF_S[min(retries, len(BACKOFF_S) - 1)])


def _current_generation(conn: sqlite3.Connection, job: jobs.Job) -> bool:
    """True when the job was queued since the session's last ledger reset: every job of a
    session whose ledger was never reset is, and after a reset its id is the one a capture
    gives its range now (`jobs.segment_job_id`). A job queued before a reset is not."""
    session_id = job.session_id or ""
    generation = db.ledger_generation(conn, session_id)
    return generation == 0 or job.id == jobs.segment_job_id(session_id, job.start_offset,
                                                            generation)


def _commit_dropped(conn: sqlite3.Connection, job: jobs.Job) -> None:
    """Take a dropped job's range out of the way of the session's later jobs, as it will never
    be processed. A range of the session's current generation (`_current_generation`) moves
    the ledger to its end when the ledger already reaches its start, across the skips it
    reaches too (`db.ledger_reach`), and is otherwise recorded as a skip
    (`db.ledger_skip_range`), crossed once the work before it commits. A range queued before a
    reset is left alone either way, as it says nothing about the transcript's new bytes."""
    if not job.session_id or job.end_offset is None or not _current_generation(conn, job):
        return
    if db.ledger_reach(conn, job.session_id) >= job.start_offset:
        db.ledger_commit(conn, job.session_id, job.end_offset, None)
    else:
        db.ledger_skip_range(conn, job.session_id, job.start_offset, job.end_offset)


def _record_drop(conn: sqlite3.Connection, job: jobs.Job, reason: str, now: float) -> None:
    """The terminal decision for a job about to be dropped, in one transaction and before its
    last queue file is removed: the ledger as `_commit_dropped` moves it, and the run's
    outcome. A job that never reached `start_run` gets a run row then, started at its
    creation, so the drop is on record; a dropped run takes no place in the hourly budget
    (`db.runs_since`).

    A job that applied its own work is not dropped: a run recorded done keeps it and the
    ledger, and a marked job's run left open or marked for another try is closed as done
    (`_close_applied_run`), which keeps its place in the hourly budget. A job that applied only
    some of its segments and never reached the commit that ends it is closed as done with the
    reason `PARTIAL_REASON`, so the failure stays listed (`status`). Its range still goes out
    of the way as for a drop: a job that stopped partway never commits the rest, and for one
    whose own commit ended it the ledger is already past it. Work other jobs did does not
    count. Doing it again changes nothing, so a drop interrupted after this is finished by the
    next worker's recovery (`jobs.reclaim_stale`)."""
    with db.transaction(conn):
        if _run_outcome(conn, job.id) in FINAL_OUTCOMES:
            return
        applied = _close_applied_run(conn, job, now, PARTIAL_REASON)
        _commit_dropped(conn, job)
        if not applied:
            db.run_closed(conn, job.id, job.account, job.repo_id, job.created, "dropped",
                          reason, now, json.dumps({"kind": job.kind}))


def _waits_for_checkout(job: jobs.Job, exc: Exception, now: float) -> bool:
    """True when a segment job failed because its checkout is missing
    (`pipeline.CheckoutMissing`, `pipeline.RepoMismatch`) and, judged at `now`, it is less than
    `CHECKOUT_WAIT_S` old: the try waits for the checkout without counting an attempt."""
    return (job.kind == "segment"
            and isinstance(exc, (pipeline.CheckoutMissing, pipeline.RepoMismatch))
            and now - job.created < CHECKOUT_WAIT_S)


def handle_failure(paths: StorePaths, c: jobs.Claimed, exc: Exception, now: float,
                   conn: Optional[sqlite3.Connection] = None) -> str:
    """Apply the retry policy to a failed claim.

    Returns "requeued-usage", "requeued-transient", "requeued-unfinished", "requeued-checkout"
    (a missing checkout, `_waits_for_checkout`), "requeued-config", "requeued-lock", "retry", "dropped", or "lost"
    when another worker now owns the job. With conn, a job to drop has its decision recorded
    (`_record_drop`) before its file is removed, and a usage limit sets the account's
    cooldown."""
    job = c.job
    if isinstance(exc, LockLost):
        if jobs.requeue(paths, c, now, count_attempt=False):
            log(paths, "job-requeued", job=job.id, outcome="requeued-lock", reason="LockLost")
            return "requeued-lock"
        log(paths, "job-lost", job=job.id, step="requeue")
        return "lost"
    usage = isinstance(exc, UsageLimitError)
    transients = _transients(job)
    transient = isinstance(exc, TransientError) and transients < MAX_TRANSIENT
    # The transcript cannot be measured until its last record ends: never a reason to drop.
    unfinished = isinstance(exc, UnfinishedRecord)
    checkout = _waits_for_checkout(job, exc, now)
    config_unreadable = isinstance(exc, ConfigUnreadable)
    free = usage or transient or unfinished or checkout or config_unreadable
    if not free and job.attempts >= MAX_RETRIES:
        if conn is not None:
            with db.transaction(conn):
                _record_drop(conn, job, type(exc).__name__, now)
                if isinstance(exc, RunnerError) and _run_outcome(conn, job.id) == "dropped":
                    conn.execute("UPDATE runs SET code=?, exit_code=?, api_status=? WHERE job_id=?",
                                 (exc.code, exc.exit, exc.status, job.id))
        if jobs.drop(paths, c, "retries-exhausted"):
            return "dropped"
        log(paths, "job-lost", job=job.id, step="drop")
        return "lost"
    retries = _retries(job)
    not_before = now + _delay(exc, retries)
    payload = dict(job.payload, retries=retries + 1)
    payload.pop("wait", None)
    if checkout or unfinished:
        payload["wait"] = "checkout" if checkout else "unfinished"
    elif config_unreadable:
        payload["wait"] = "config"
    if isinstance(exc, TransientError):
        payload["transient"] = transients + 1
    c.job = replace(job, payload=payload)
    if jobs.requeue(paths, c, not_before, count_attempt=not free):
        outcome = ("requeued-usage" if usage
                   else "requeued-transient" if transient
                   else "requeued-unfinished" if unfinished
                   else "requeued-config" if config_unreadable
                   else "requeued-checkout" if checkout else "retry")
        log(paths, "job-requeued", job=job.id, outcome=outcome, reason=type(exc).__name__)
        if usage and conn is not None:
            db.meta_set(conn, _cooldown_key(job.account), repr(not_before))
        return outcome
    c.job = job
    log(paths, "job-lost", job=job.id, step="requeue")
    return "lost"


class _GuardedRunner:
    """Refreshes the worker's locks and the running job's claim before each model call; a
    lost lock, or a claim that is gone, stops the job."""

    def __init__(self, inner: ModelRunner, slot: Slot,
                 claim: Optional[jobs.Claimed] = None) -> None:
        self.inner = inner
        self.slot = slot
        self.claim = claim

    def bound_to(self, claim: jobs.Claimed) -> "_GuardedRunner":
        return _GuardedRunner(self.inner, self.slot, claim)

    def run(self, prompt: str, *, model: str, effort: str, schema: dict,
            timeout: float) -> dict:
        if not self.slot.refresh():
            raise LockLost("lock lost before a model call")
        if self.claim is not None:
            try:
                os.utime(str(self.claim.path))  # keeps the claim from looking abandoned
            except OSError:
                raise LockLost("claim lost before a model call")
        return self.inner.run(prompt, model=model, effort=effort, schema=schema,
                              timeout=timeout)


def _already_done(conn: sqlite3.Connection, job: jobs.Job) -> bool:
    """True when the job's range ends at or before what the ledger has committed.

    A range that ends before it starts (a capture that found the transcript shorter) is never
    done here: the pipeline measures the file again and resets the ledger only if it shrank."""
    if job.end_offset is None or not job.session_id or job.end_offset < job.start_offset:
        return False
    return job.end_offset <= db.ledger_get(conn, job.session_id).offset


def _current_choices(cfg: Config, paths: StorePaths) -> Config:
    """`cfg` with the settings the person chooses (`CHOICES`: how folder edits are imported
    and delivered) read again from the store's configuration, which may have changed since
    the worker started."""
    fresh = load_config(paths.config)
    return replace(cfg, **{key: getattr(fresh, key) for key in CHOICES})


def _delivery(deps: pipeline.Deps, job: jobs.Job, account: str) -> Callable[[Repo], None]:
    """What the pipeline calls after it changed the store: bring the repository's skill
    folders up to date, the way a session start does, under the settings as they are now. A
    failure is logged and does not fail the job; the next session start delivers again."""
    def materialize(repo: Repo) -> None:
        cfg = _current_choices(deps.cfg, deps.paths)
        deliver.deliver_safely(deps.conn, deps.paths, repo, cfg, Path(deps.home), account,
                               job.env_tag, "worker")
    return materialize


def _cli_codes(exc: Exception) -> Dict[str, object]:
    """The model executable's own codes for a failed run (`RunnerError.code`, `exit` and
    `status`), the ones it has: fixed codes and numbers, never text, so they may be logged."""
    if not isinstance(exc, RunnerError):
        return {}
    found = {"code": exc.code, "exit": exc.exit, "status": exc.status}  # type: Dict[str, object]
    return {key: value for key, value in found.items() if value is not None}


def _run_job(paths: StorePaths, conn: sqlite3.Connection, deps: pipeline.Deps, cfg: Config,
             account: str, c: jobs.Claimed, clock: Callable[[], float]) -> str:
    """Run one claimed job; returns the outcome. A job the hourly budget has no place for
    (`start_run`) is put back unchanged and the outcome is "budget"."""
    job = c.job
    final = _run_outcome(conn, job.id)
    if final in FINAL_OUTCOMES:
        outcome = "already-finished" if jobs.finish(paths, c) else "lost"
        log(paths, "job-finished", job=job.id, outcome=outcome, reason=final)
        return outcome
    if _already_done(conn, job):
        _close_moot_run(conn, job, "already-done", clock())
        if jobs.finish(paths, c):
            outcome = "already-done"
        else:
            outcome = "lost"
            log(paths, "job-lost", job=job.id, step="finish")
        log(paths, "job-finished", job=job.id, outcome=outcome)
        return outcome
    if job.kind not in ("segment", "merge", polish.KIND):
        if jobs.drop(paths, c, "unsupported-kind"):
            return "dropped"
        log(paths, "job-lost", job=job.id, step="drop")
        return "lost"
    if job.kind in ("merge", polish.KIND) and _close_applied_run(conn, job, clock()):
        # An earlier attempt applied its work and stopped before closing the run.
        if jobs.finish(paths, c):
            outcome = "done"
        else:
            outcome = "lost"
            log(paths, "job-lost", job=job.id, step="finish")
        log(paths, "job-finished", job=job.id, outcome=outcome, reason="already-applied")
        return outcome
    if job.kind == "merge":
        group, why = upkeep.prepare_merge(conn, job)
        if not group:  # nothing to ask the model: no run, no budget
            _close_moot_run(conn, job, "nothing-to-merge", clock())  # an earlier attempt's run
            outcome = "nothing-to-merge" if jobs.finish(paths, c) else "lost"
            log(paths, "job-finished", job=job.id, outcome=outcome, reason=why)
            return outcome
    polish_targets = []
    if job.kind == polish.KIND:
        polish_targets = polish.targets(job, conn)
        if not polish_targets:
            _close_moot_run(conn, job, "already-done", clock())
            outcome = "already-done" if jobs.finish(paths, c) else "lost"
            log(paths, "job-finished", job=job.id, outcome=outcome)
            return outcome
    if isinstance(deps.runner, _GuardedRunner):
        deps = replace(deps, runner=deps.runner.bound_to(c))
    now = clock()
    earlier = (jobs.earlier_jobs(paths, job.session_id, job.start_offset, job.id)
               if job.session_id else [])
    if earlier:
        not_before = max([job.not_before, now + WAIT_S] + [e.not_before for e in earlier])
        if jobs.requeue(paths, c, not_before, count_attempt=False):
            return "waiting-earlier"
        log(paths, "job-lost", job=job.id, step="requeue")
        return "lost"
    before = _run_row(conn, job.id)
    if not start_run(conn, job, account, cfg.hourly_job_budget, now):
        if not jobs.requeue(paths, c, job.not_before, count_attempt=False):
            log(paths, "job-lost", job=job.id, step="requeue")
        return "budget"
    reason = None  # type: Optional[str]
    codes = {}  # type: Dict[str, object]
    failure = None
    summary = None
    given_back = False
    try:
        if job.kind == "merge":
            upkeep.process_merge(job, deps)
        elif job.kind == polish.KIND:
            changed = polish.process(job, deps, polish_targets)
            summary = json.dumps({"kind": job.kind, "applied": changed, "nothing": 0, "skipped": {}})
        else:
            results = pipeline.process_job(job, replace(deps, materialize=_delivery(deps, job, account)))
            summary = json.dumps({
                "kind": job.kind,
                "applied": sum(r.status == "applied" for r in results),
                "nothing": sum(r.status == "nothing" for r in results),
                "skipped": dict(Counter(r.reason or "other" for r in results if r.status == "skipped"))})
        # Recorded, and the job's applied mark forgotten, before the queue file goes: a worker
        # that stops in between leaves the file for recovery, which finds the run done.
        with db.transaction(conn):
            db.run_finished(conn, job.id, "done", None, clock(), None, None, None, summary)
            db.forget_job_applied(conn, job.id)
        if jobs.finish(paths, c):
            outcome = "done"
        else:
            outcome = "lost"
            log(paths, "job-lost", job=job.id, step="finish")
    except Exception as exc:
        reason = type(exc).__name__
        codes = _cli_codes(exc)
        failure = exc if isinstance(exc, RunnerError) else None
        failed = clock()  # one time for both, so the give-back and the requeue agree
        if (isinstance(exc, UnfinishedRecord) or _waits_for_checkout(job, exc, failed)
                or (isinstance(exc, ConfigUnreadable) and not exc.called_model)):
            # Given back before the requeue: a worker that stops in between holds no place.
            _give_back_place(conn, job.id, before)
            given_back = True
        outcome = handle_failure(paths, c, exc, failed, conn)
    if outcome != "done" and not given_back:  # a run given back stays as it was, lost or not
        _finish_run(conn, job.id, outcome, reason, clock(), failure)
    log(paths, "job-finished", job=job.id, outcome=outcome, reason=reason, **codes)
    return outcome


def _open_store(paths: StorePaths) -> Optional[sqlite3.Connection]:
    try:
        conn = db.connect(paths.db, STORE_BUSY_TIMEOUT_S)
    except (sqlite3.Error, OSError):
        log(paths, "worker-store-error", reason="open")
        return None
    try:
        db.migrate(conn)
    except (sqlite3.Error, OSError, db.SchemaTooNew):
        conn.close()
        log(paths, "worker-store-error", reason="migrate")
        return None
    return conn


def _loop(paths: StorePaths, conn: sqlite3.Connection, deps: pipeline.Deps, cfg: Config,
          account: str, slot: Slot, clock: Callable[[], float], counts: "Counter[str]") -> str:
    """Claim and run jobs until none is left; returns the reason it stopped."""
    while True:
        if not slot.refresh():
            return "lock-lost"
        now = clock()
        # The hourly budget is checked per job (`start_run`), so a retried job keeps its place.
        if _cooling_down(conn, account, now):
            return "usage-limit"
        # A job whose run the budget already counts is taken first: it keeps its place, so an
        # older job the budget has no place for does not hold it back.
        c = jobs.claim(paths, account, now,
                       prefer=db.jobs_counted_since(conn, account, now - HOUR_S))
        if c is None:
            return "empty"
        try:
            outcome = _run_job(paths, conn, deps, cfg, account, c, clock)
        except Exception as exc:
            log(paths, "job-error", job=c.job.id, reason=type(exc).__name__)
            try:
                outcome = handle_failure(paths, c, exc, clock(), conn)
            except Exception as inner:
                log(paths, "job-error", job=c.job.id, reason=type(inner).__name__)
                outcome = "error"
        counts[outcome] += 1
        if outcome in ("budget", "usage-limit"):
            return outcome
        if outcome == "requeued-usage":
            return "usage-limit"
        if outcome == "requeued-transient":
            return "transient"
        if outcome == "requeued-lock":
            return "lock-lost"


def _account_problem(env: Mapping[str, str], account: str, home: str) -> Optional[str]:
    """A reason code when the environment and the account argument disagree about which
    account the model runs would bill, or when a named account cannot be bound; None when
    they agree.

    A worker started by hand (its environment lacks the `CLAUDALYST_WORKER` mark a spawned
    worker carries) is unbound unless its shell resolves to the account
    (`accounts.shell_account`), whatever the shell names: a scrubbed shell without the variable
    cannot tell, not even the default account. A spawned worker inherits its session's
    environment as is: a named account is unbound in a scrubbed environment without the
    configuration variable, and a variable naming another account is a mismatch."""
    if account != accounts.DEFAULT and not os.path.isabs(account):
        return "account-invalid"
    expected = (account if account == accounts.DEFAULT
                else os.path.normpath(os.path.abspath(account)))
    if env.get("CLAUDALYST_WORKER") != "1":
        shell = accounts.shell_account(env, Path(home))
        if shell is None or shell.skip_reason is not None or shell.key != expected:
            return "account-unbound"
        return None
    if account != accounts.DEFAULT and not env.get("CLAUDE_CONFIG_DIR", ""):
        if not accounts.from_transcript(env):
            return "account-unbound"  # scrubbed and unnamed: the model run could not be bound
    if env.get("CLAUDE_CONFIG_DIR", ""):
        resolved = accounts.resolve_account(env, None, Path(home))
        if resolved.skip_reason is not None or resolved.key != expected:
            return "account-mismatch"
    return None


def run_worker(paths: StorePaths, env: Mapping[str, str], account: str,
               runner: Optional[ModelRunner] = None,
               clock: Callable[[], float] = time.time,
               cfg: Optional[Config] = None) -> int:
    """Run the queued jobs of one account while holding the store shared (`lifetime`); a
    purge in progress ends the run before anything is created or claimed. Always returns 0."""
    with lifetime.shared(paths) as held:
        if not held:
            return 0
        return _run_worker(paths, env, account, runner, clock, cfg)


def _run_worker(paths: StorePaths, env: Mapping[str, str], account: str,
                runner: Optional[ModelRunner], clock: Callable[[], float],
                cfg: Optional[Config]) -> int:
    """Run the queued jobs of one account; always returns 0.

    The store folders are created (private, marked) before anything is logged, read or locked.
    `env` is the hook's environment (the hook sets the configuration folder itself when a
    scrubbed session needs it); model runs get it unchanged with the worker guard added, and
    the configuration folder is never taken from `account` alone. A configuration folder in
    `env` that is relative or names another account than `account` ends the run before
    anything is claimed. `runner` replaces the model executable (tests)."""
    counts = Counter()  # type: Counter[str]
    reason = "error"
    slot = None  # type: Optional[Slot]
    conn = None  # type: Optional[sqlite3.Connection]
    try:
        ensure_dirs(paths)
        config = cfg if cfg is not None else load_config(paths.config)
        found = home_from_env(env)
        if found is None:
            reason = "home-unknown"  # no absolute home folder to resolve the account with
            return 0
        home = str(found)
        problem = _account_problem(env, account, home)
        if problem is not None:
            log(paths, "account-mismatch", reason=problem)
            reason = problem
            return 0
        stale_after = max(LOCK_STALE_S, 3.0 * config.model_timeout_s)
        slot = acquire_slot(paths, account, config.max_workers, stale_after)
        if slot is None:
            reason = "no-slot"
            return 0
        conn = _open_store(paths)
        if conn is None:
            reason = "store-error"
            return 0
        paths.worker_cwd.mkdir(parents=True, exist_ok=True)
        model_env = accounts.worker_env(env, accounts.Account(account, None, None))
        model_runner = runner if runner is not None else CliRunner(model_env, paths.worker_cwd)
        deps = pipeline.Deps(paths=paths, conn=conn, cfg=config,
                             runner=_GuardedRunner(model_runner, slot), clock=clock, home=home)
        # A claim is refreshed before each model call, so it must outlast one call.
        reclaim_s = max(max(config.reclaim_minutes, MIN_RECLAIM_MINUTES) * 60.0,
                        2.0 * config.model_timeout_s)
        jobs.reclaim_stale(paths, clock(), reclaim_s, MAX_RETRIES,
                           on_drop=lambda job: _record_drop(conn, job, "retries-exhausted",
                                                            clock()),
                           is_final=lambda job: _run_outcome(conn, job.id) in FINAL_OUTCOMES)
        reason = _loop(paths, conn, deps, config, account, slot, clock, counts)
    except Exception as exc:
        log(paths, "worker-error", reason=type(exc).__name__)
    finally:
        if conn is not None:
            conn.close()
        if slot is not None:
            slot.release()
        log(paths, "worker-finished", reason=reason, jobs=sum(counts.values()),
            done=counts["done"], retried=(counts["retry"] + counts["requeued-usage"]
                     + counts["requeued-transient"] + counts["requeued-unfinished"]
                     + counts["requeued-checkout"] + counts["requeued-config"]),
            dropped=counts["dropped"])
    return 0
