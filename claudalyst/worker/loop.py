"""The worker itself (`run_worker`): it claims the account's jobs and runs each through the
pipeline."""

import json
import sqlite3
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, Tuple

from .. import accounts, db, deliver, jobs, lifetime, pipeline, polish, upkeep
from ..config import CHOICES, Config, ConfigUnreadable, load_config
from ..identity import Repo, resolve_repo
from ..locks import Lock
from ..log import log
from ..paths import StorePaths, ensure_dirs, home_from_env
from ..runner import CliRunner, ModelRunner, RunnerError
from ..transcript import UnfinishedRecord
from .common import (FINAL_OUTCOMES, HOUR_S, LOCK_STALE_S, MAX_RETRIES,
                     STORE_BUSY_TIMEOUT_S, Slot, WAIT_S, _account_problem, _close_applied_run,
                     _close_moot_run, _finish_run, _give_back_place, _run_outcome, _run_row,
                     _shrink_report, _store_present, acquire_slot, note_os_lock, reclaim_age,
                     start_run)
from .failure import _free_on_recovery, _record_drop, _waits_for_checkout, handle_failure
from .guard import _GuardedRunner, _UsageGuard, _keep_hold
from .usage import _adopt_legacy_wait, account_wait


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
    failure is logged and does not fail the job; the next session start delivers again. A
    folder that no longer resolves to the repository (another checkout took its path while the
    model ran) gets nothing: its own sessions deliver what belongs there."""
    def materialize(repo: Repo) -> None:
        if resolve_repo(repo.root).id != repo.id:
            return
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
             account: str, c: jobs.Claimed, clock: Callable[[], float],
             guard: Optional[_UsageGuard] = None) -> str:
    """Run one claimed job; returns the outcome. A failure goes to `handle_failure`, with
    `guard`, which keeps what the store refused to record. A job the hourly budget has no place for
    (`start_run`) is put back unchanged and the outcome is "budget". A segment job waits
    ("waiting-earlier", no attempt counted) while an earlier part of its session is queued, or
    while a queue file that cannot be read may hold one and the ledger does not reach the job's
    start (`db.ledger_reach`, which counts recorded skips), which it logs as `job-waiting` with
    reason `earlier-unreadable`. A part a scan misses still never moves the ledger past an
    earlier one (`pipeline.process_job`). A job whose earlier attempt
    did all its work (`db.mark_job_applied`, complete: a segment job's range committed or
    recorded as a skip) and stopped before closing the run has the run closed as done, with no
    model call; a segment job that did only part of it runs again. A job whose id has a
    finished run is finished without running, unless that run is no receipt (`_run_outcome`).
    A shrink report (`_shrink_report`) reads and writes no run in any outcome: it is never
    finished by a run on record, takes no place in the hourly budget, and its success, failure
    or retry leaves no row under its id, so a job that later takes that id runs, is recovered
    and is budgeted on its own."""
    job = c.job
    shrink = _shrink_report(job)
    final = None if shrink else _run_outcome(conn, job.id)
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
    if ((job.kind in ("merge", polish.KIND)
         or (job.kind == "segment" and not shrink
             and not db.job_applied_in_part(conn, job.id)))
            and _close_applied_run(conn, job, clock())):
        # An earlier attempt applied its work (all of it, for a segment job: one that applied
        # only part replays) and stopped before closing the run.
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
    unread = []  # type: List[Path]
    earlier = (jobs.earlier_jobs(paths, job.session_id, job.start_offset, job.id, unread)
               if job.session_id else [])
    if unread and job.session_id and job.start_offset > db.ledger_reach(conn, job.session_id):
        # A file that could not be read may hold an earlier part of this session that the
        # ledger does not cover yet, committed or skipped: this one waits for it, with the cause
        # in its log.
        if jobs.requeue(paths, c, max(job.not_before, now + WAIT_S), count_attempt=False):
            log(paths, "job-waiting", job=job.id, reason="earlier-unreadable")
            return "waiting-earlier"
        log(paths, "job-lost", job=job.id, step="requeue")
        return "lost"
    if earlier:
        not_before = max([job.not_before, now + WAIT_S] + [e.not_before for e in earlier])
        if jobs.requeue(paths, c, not_before, count_attempt=False):
            return "waiting-earlier"
        log(paths, "job-lost", job=job.id, step="requeue")
        return "lost"
    before = None if shrink else _run_row(conn, job.id)
    if not shrink and not start_run(conn, job, account, cfg.hourly_job_budget, now):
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
        # that stops in between leaves the file for recovery, which finds the run done. A
        # shrink report has neither, and recovery runs it again.
        if not shrink:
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
        if not shrink and (isinstance(exc, UnfinishedRecord)
                           or _waits_for_checkout(job, exc, failed)
                           or (isinstance(exc, ConfigUnreadable) and not exc.called_model)):
            # Given back before the requeue: a worker that stops in between holds no place.
            _give_back_place(conn, job.id, before)
            given_back = True
        outcome = handle_failure(paths, c, exc, failed, conn, guard)
    # A run given back stays as it was, lost or not; a shrink report has none.
    if outcome != "done" and not given_back and not shrink:
        try:
            _finish_run(conn, job.id, outcome, reason, clock(), failure)
        except sqlite3.Error as exc:
            # The job file is settled already: never handled again as a failure. The open run
            # starts afresh with the job's next try (`start_run`).
            log(paths, "run-record-error", job=job.id, reason=type(exc).__name__)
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
          account: str, slot: Slot, clock: Callable[[], float], counts: "Counter[str]",
          guard: Optional[_UsageGuard] = None) -> str:
    """Claim and run jobs until none is left; returns the reason it stopped. `guard` keeps
    what the store refused to record (`handle_failure`); the pause or wait it holds stops the
    loop at the usage limit like one on record (`_UsageGuard.ahead`)."""
    while True:
        if not slot.refresh():
            return "lock-lost"
        now = clock()
        # The hourly budget is checked per job (`start_run`), so a retried job keeps its place.
        kept = guard.ahead() if guard is not None else 0.0
        if max(account_wait(paths, conn, cfg, account), kept) > now:
            return "usage-limit"
        # A job whose run the budget already counts is taken first: it keeps its place, so an
        # older job the budget has no place for does not hold it back.
        c = jobs.claim(paths, account, now,
                       prefer=db.jobs_counted_since(conn, account, now - HOUR_S))
        if c is None:
            return "empty"
        try:
            outcome = _run_job(paths, conn, deps, cfg, account, c, clock, guard)
        except Exception as exc:
            log(paths, "job-error", job=c.job.id, reason=type(exc).__name__)
            try:
                outcome = handle_failure(paths, c, exc, clock(), conn, guard)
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


def run_worker(paths: StorePaths, env: Mapping[str, str], account: str,
               runner: Optional[ModelRunner] = None,
               clock: Callable[[], float] = time.time,
               cfg: Optional[Config] = None,
               sleep: Callable[[float], None] = time.sleep) -> int:
    """Run the queued jobs of one account while holding the store shared (`lifetime`); a purge in
    progress ends the run before anything is created or claimed. A credits pause, usage-limit
    wait or job's usage refusal the store would not record makes the worker keep the account's
    lock, outside the store hold, until the store takes it or it is over (`_keep_hold`). A run
    stopped by the account's usage limit or credits pause starts nothing: the account's queued
    work waits for the next session hook's worker, which honors the wait, takes the hourly try
    when one is allowed, and runs the queue once the wait is over. Always returns 0."""
    keep = []  # type: List[Tuple[Lock, _UsageGuard]]
    with lifetime.shared(paths) as held:
        if not held:
            return 0
        _run_worker(paths, env, account, runner, clock, cfg, keep, sleep)
    for lock, guard in keep:
        _keep_hold(paths, account, lock, guard, clock, sleep)
    return 0


def _run_worker(paths: StorePaths, env: Mapping[str, str], account: str,
                runner: Optional[ModelRunner], clock: Callable[[], float],
                cfg: Optional[Config], keep: Optional[list] = None,
                sleep: Callable[[float], None] = time.sleep) -> None:
    """Run the queued jobs of one account.

    The folders of an existing store (`_store_present`) are completed (private) before
    anything is logged, read or locked; a missing store, such as one a purge removed, is never
    made again, even in a folder the purge left.
    A usage guard left with something the store would not record is handed to `keep` with the
    account's lock, which is then not released here; with nowhere to hand it, the lock is let
    go. A usage-limit wait an earlier version recorded is taken over first
    (`_adopt_legacy_wait`); one cut short leaves the account at that wait, and the next session
    hook's worker takes it up again. A stale job is recovered without an attempt when its last
    try ended at the usage limit or its account is held elsewhere (`_free_on_recovery`), once
    older than `reclaim_age`.
    An account lock that file locking keeps from it (`Lock.problem`: an OS lock the system
    refuses or cannot probe, as on a filesystem whose `flock` fails, "os-lock-failed"; or a lock
    file this user cannot open, kept as held, "lock-denied") stops it with that reason, recorded
    in the store for the account from the first time (`note_os_lock`) for `status` and Queue,
    until a worker takes the account's lock again, even one that then finds no slot free.
    `env` is the hook's environment (the hook sets the configuration folder itself when a
    scrubbed session needs it); model runs get it unchanged with the worker guard added, and
    the configuration folder is never taken from `account` alone. A configuration folder in
    `env` that is relative or names another account than `account` ends the run before
    anything is claimed. `runner` replaces the model executable (tests)."""
    counts = Counter()  # type: Counter[str]
    reason = "error"
    usage_guard = None  # type: Optional[_UsageGuard]
    slot = None  # type: Optional[Slot]
    conn = None  # type: Optional[sqlite3.Connection]
    try:
        if not _store_present(paths):
            reason = "gone"
            return
        ensure_dirs(paths)
        config = cfg if cfg is not None else load_config(paths.config)
        found = home_from_env(env)
        if found is None:
            reason = "home-unknown"  # no absolute home folder to resolve the account with
            return
        home = str(found)
        problem = _account_problem(env, account, home)
        if problem is not None:
            log(paths, "account-mismatch", reason=problem)
            reason = problem
            return
        stale_after = max(LOCK_STALE_S, 3.0 * config.model_timeout_s)
        seen = []  # type: List[Optional[str]]
        slot = acquire_slot(paths, account, config.max_workers, stale_after, seen)
        if slot is None:
            reason = (seen[0] if seen else None) or "no-slot"
            if seen:  # a lock problem, or the account lock taken: either is recorded
                conn = _open_store(paths)
                if conn is not None:
                    note_os_lock(conn, account, seen[0], clock())
            return
        conn = _open_store(paths)
        if conn is None:
            reason = "store-error"
            return
        note_os_lock(conn, account, None)
        _adopt_legacy_wait(paths, conn, account, clock())
        paths.worker_cwd.mkdir(parents=True, exist_ok=True)
        model_env = accounts.worker_env(env, accounts.Account(account, None, None))
        model_runner = runner if runner is not None else CliRunner(model_env, paths.worker_cwd)
        usage_guard = _UsageGuard(paths, conn, config, account, clock, sleep)
        guarded = _GuardedRunner(model_runner, slot, gate=usage_guard.gate,
                                 observe=usage_guard.observe, plain=usage_guard.plain)
        deps = pipeline.Deps(paths=paths, conn=conn, cfg=config, runner=guarded, clock=clock,
                             home=home)
        jobs.reclaim_stale(paths, clock(), reclaim_age(config), MAX_RETRIES,
                           on_drop=lambda job: _record_drop(conn, job, "retries-exhausted",
                                                            clock()),
                           is_final=lambda job: _run_outcome(conn, job.id) in FINAL_OUTCOMES,
                           is_free=lambda job: _free_on_recovery(paths, conn, account, job))
        reason = _loop(paths, conn, deps, config, account, slot, clock, counts, usage_guard)
    except Exception as exc:
        log(paths, "worker-error", reason=type(exc).__name__)
    finally:
        unkept = usage_guard is not None and not usage_guard.flush()
        if conn is not None:
            conn.close()
        if slot is not None:
            slot.slot_lock.release()
            if unkept and keep is not None and usage_guard is not None:
                keep.append((slot.account_lock, usage_guard))
            else:
                slot.account_lock.release()
        if _store_present(paths):  # a store a purge removed gets no log of its own back
            log(paths, "worker-finished", reason=reason, jobs=sum(counts.values()),
                done=counts["done"], retried=(counts["retry"] + counts["requeued-usage"]
                         + counts["requeued-transient"] + counts["requeued-unfinished"]
                         + counts["requeued-checkout"] + counts["requeued-config"]),
                dropped=counts["dropped"])
