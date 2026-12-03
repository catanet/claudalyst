"""The account's usage-limit wait, its credits pause and the plan usage calls report: where each is
recorded, which is in force, and how a run ends a wait."""

import json
import math
import sqlite3
import time
from contextlib import contextmanager, nullcontext
from typing import Callable, Dict, Iterator, NamedTuple, Optional, Tuple

from .. import db, jobs
from ..config import Config, load_config
from ..log import log
from ..paths import StorePaths
from ..runner import RateLimits, UsageLimitError
from .common import (COOLDOWN_KEY, HOLD_KEY, LIMIT_REASONS, MAX_DELAY_S, NO_RESET_HOLD_S,
                     PROBE_KEY, PROBE_S, USAGE_KEY, _account_hash, _number)


def _cooldown_key(account: str) -> str:
    return COOLDOWN_KEY + _account_hash(account)


class AccountWaiting(UsageLimitError):
    """A model call refused before it starts because the account must wait: the wait on record
    stays as it is, and the job stays due behind it."""


class CreditsHeld(AccountWaiting):
    """A model call refused because the account is paused after a call billed to credits."""


class TryUnreserved(AccountWaiting):
    """A model call refused because the hourly try of the usage-limit wait in force could not
    be taken (`_reserve_try`): the job waits `retry_after`, never past that wait's reset
    `until` (`handle_failure`)."""

    def __init__(self, message: str = "usage limit reached",
                 retry_after: Optional[float] = None, until: float = 0.0) -> None:
        super().__init__(message, retry_after)
        self.until = until


def _meta_time(conn: sqlite3.Connection, key: str) -> float:
    try:
        until = float(db.meta_get(conn, key) or "")
    except (ValueError, OverflowError):
        return 0.0
    return until if math.isfinite(until) else 0.0


def cooldown_until(conn: sqlite3.Connection, account: str) -> float:
    """The account's cooldown on record, which an earlier version reads as its usage-limit
    wait: the reset of the wait in force, or the end of a credits pause kept there for an
    earlier version that is later (`_set_hold`); 0 when there is none. `_wait` tells them
    apart."""
    return _meta_time(conn, _cooldown_key(account))


def _hold_key(account: str) -> str:
    return HOLD_KEY + _account_hash(account)


def credits_hold_until(conn: sqlite3.Connection, account: str) -> float:
    """When the pause after a call billed to credits ends; 0 when there is none. It applies only
    while the `credits` setting is pause (`account_wait`)."""
    return _meta_time(conn, _hold_key(account))


def _set_hold(conn: sqlite3.Connection, account: str, hold: float) -> None:
    """Extend the account's credits pause to `hold`, never shortening it, and keep the cooldown
    (`cooldown_until`) at least as late: an earlier version knows no credits pause, but stops
    the account's workers at the cooldown, so it makes no call during the pause either."""
    if hold > credits_hold_until(conn, account):
        db.meta_set(conn, _hold_key(account), repr(hold))
    held = credits_hold_until(conn, account)
    if held > cooldown_until(conn, account):
        db.meta_set(conn, _cooldown_key(account), repr(held))


def mirror_hold(paths: StorePaths, conn: sqlite3.Connection, cfg: Config, account: str,
                now: float) -> None:
    """Keep the cooldown at least as late as the credits pause in force (`_set_hold`), for a
    pause recorded under its own key alone, as an earlier version that knows the pause records
    it: an earlier version that knows no credits pause then makes no call during it either. A
    usage-limit wait on record keeps its reset and hourly try (`_probe_record`); one an earlier
    version recorded and not yet taken over (`_legacy_wait`) is left as it is, as it would
    then read as the pause and its reset would be lost. A store that refuses the write is left
    as it is, for the next worker."""
    try:
        if held_until(paths, conn, cfg, account) <= max(now, cooldown_until(conn, account)):
            return
        with db.transaction(conn):
            if not _legacy_wait(conn, account, now):
                _set_hold(conn, account, credits_hold_until(conn, account))
    except sqlite3.Error as exc:
        log(paths, "usage-record-error", reason=type(exc).__name__)


def _mirrored(conn: sqlite3.Connection, account: str) -> bool:
    """True when the cooldown on record is the credits pause's end kept for an earlier version
    (`_set_hold`), not the reset of a usage-limit wait."""
    cooldown = cooldown_until(conn, account)
    return cooldown > 0 and cooldown == credits_hold_until(conn, account)


def _setting(paths: StorePaths, cfg: Config, fresh: bool) -> str:
    """The `credits` setting: read from the store now when fresh (a worker), else cfg's (a view
    that reloads its settings itself, and should not log a bad file on every refresh)."""
    return _credits(paths, cfg) if fresh else cfg.credits


class _Wait(NamedTuple):
    """A usage-limit wait as recorded: its reset (0 when there is none), its hourly try (0 for
    none), what the refusing call said about extra usage, and when the refusal was recorded
    (0 for one an earlier version recorded, or a record that predates this)."""
    until: float
    at: float
    overage: Optional[str]
    since: float


def _wait(paths: StorePaths, conn: sqlite3.Connection, account: str) -> _Wait:
    """The usage-limit wait in force: the one the store records. Its reset, hourly try and word
    on extra usage go together: an older wait never lends its reset or its try to a newer one,
    and one ended since stays ended (`_end_wait`). A credits pause kept in the cooldown for an
    earlier version (`_mirrored`) is no wait: the wait is the one its hourly-try record names,
    or none. A wait the store refused is in no record: the worker that holds it keeps the
    account until the store takes it or it is over (`_keep_hold`). Its records are read in one
    snapshot of the store (`snapshot`), so a refusal committed meanwhile never mixes with it."""
    with snapshot(conn):
        value = _probe_record(conn, account)
        if value is not None:
            until = _number(value.get("until")) or 0.0
        else:
            until = 0.0 if _mirrored(conn, account) else cooldown_until(conn, account)
        at, overage, since = _probe(conn, account)
    return _Wait(until, at, overage, since)


@contextmanager
def snapshot(conn: sqlite3.Connection) -> Iterator[None]:
    """Read the block's records from one state of the store: in a read transaction, or in the
    transaction already open."""
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")  # it only read


@contextmanager
def _durable(conn: sqlite3.Connection) -> Iterator[None]:
    """Make the commits of the block reach the disk before it ends (`synchronous = FULL`), as
    the worker lets its own copy of what they record go once the store holds it: a commit the
    store has only written may not survive a power loss."""
    if conn.in_transaction:
        yield
        return
    conn.execute("PRAGMA synchronous = FULL")
    try:
        yield
    finally:
        try:
            conn.execute("PRAGMA synchronous = NORMAL")
        except sqlite3.Error:
            pass


def held_until(paths: StorePaths, conn: sqlite3.Connection, cfg: Config, account: str,
               fresh: bool = True) -> float:
    """The credits pause in force: its end while the setting is pause, else 0."""
    if _setting(paths, cfg, fresh) != "pause":
        return 0.0
    return credits_hold_until(conn, account)


def _probe_key(account: str) -> str:
    return PROBE_KEY + _account_hash(account)


def _probe_record(conn: sqlite3.Connection, account: str) -> Optional[Dict[str, object]]:
    """The hourly-try record of the usage-limit wait on record, when it names that wait's
    reset: the cooldown's, or, while the cooldown keeps a later credits pause for an earlier
    version (`_mirrored`), an earlier one. None otherwise. An earlier version, run again after
    this one, may set another reset and leave the record as it was: that record is then not
    this wait's."""
    try:
        value = json.loads(db.meta_get(conn, _probe_key(account)) or "")
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None
    until, cooldown = _number(value.get("until")), cooldown_until(conn, account)
    if until == cooldown or (until is not None and until < cooldown and _mirrored(conn, account)):
        return value
    return None


def _probe(conn: sqlite3.Connection, account: str) -> Tuple[float, Optional[str], float]:
    """The hourly try a usage-limit wait allows: when, what the refusing call said about extra
    usage, and when the refusal was recorded. (0, None, 0) when none is recorded for it
    (`_probe_record`)."""
    value = _probe_record(conn, account)
    if value is None:
        return 0.0, None, 0.0
    status = value.get("overage")
    return (_number(value.get("at")) or 0.0, status if isinstance(status, str) else None,
            _number(value.get("since")) or 0.0)


def _may_probe(setting: str, overage_status: Optional[str]) -> bool:
    """True when a try during a usage-limit wait cannot bill credits the person chose not to
    spend: they chose to use credits, or the refusing call said extra usage is refused. Any
    other or missing status may bill, so it never allows a try."""
    return setting == "use" or overage_status == "rejected"


def usage_wait(paths: StorePaths, conn: sqlite3.Connection, cfg: Config, account: str,
               fresh: bool = True) -> float:
    """When the account's usage-limit wait (`_wait`) ends under the `credits` setting now: its
    reset, or the hourly try when that cannot bill unwanted credits (`_may_probe`); 0 when
    none."""
    return wait_shown(paths, conn, cfg, account, fresh)[0]


def wait_shown(paths: StorePaths, conn: sqlite3.Connection, cfg: Config, account: str,
               fresh: bool = True) -> Tuple[float, float, float]:
    """From one read of the usage-limit wait in force (`_wait`): when it ends (`usage_wait`),
    its reset and when its refusal was recorded (`wait_seen`). A view shows the first, and a
    run the person asks for from it passes the other two to `end_wait`, so it can only end
    the wait the view showed."""
    wait = _wait(paths, conn, account)
    ends = wait.until
    if wait.until and wait.at and _may_probe(_setting(paths, cfg, fresh), wait.overage):
        ends = min(wait.until, wait.at)
    return ends, wait.until, wait.since


def wait_until(paths: StorePaths, conn: sqlite3.Connection, account: str) -> float:
    """The reset of the usage-limit wait in force (`_wait`); 0 when there is none."""
    return _wait(paths, conn, account).until


def wait_seen(paths: StorePaths, conn: sqlite3.Connection, account: str) -> Tuple[float, float]:
    """The reset of the usage-limit wait in force (`_wait`; 0 when there is none) and when its
    refusal was recorded: what a run the person asks for passes to `end_wait`."""
    wait = _wait(paths, conn, account)
    return wait.until, wait.since


def account_wait(paths: StorePaths, conn: sqlite3.Connection, cfg: Config, account: str,
                 fresh: bool = True) -> float:
    """When the account may make model calls again: the later of its usage-limit wait and the
    credits pause in force, both under the `credits` setting now; 0 when neither applies."""
    return max(usage_wait(paths, conn, cfg, account, fresh),
               held_until(paths, conn, cfg, account, fresh))


def _set_usage_wait(conn: sqlite3.Connection, account: str, until: float, probe_at: float,
                    overage_status: Optional[str], since: float = 0.0) -> None:
    """Record the usage-limit wait: its reset and its hourly-try record. The cooldown keeps a
    later credits pause for an earlier version (`_set_hold`)."""
    with db.transaction(conn):
        db.meta_set(conn, _cooldown_key(account),
                    repr(max(until, credits_hold_until(conn, account))))
        db.meta_set(conn, _probe_key(account), json.dumps(
            {"at": probe_at, "overage": overage_status, "since": since, "until": until},
            sort_keys=True))


def _end_wait(paths: StorePaths, conn: sqlite3.Connection, account: str, seen: float,
              now: float, also: Optional[Callable[[], None]] = None,
              since: Optional[float] = None) -> bool:
    """End the usage-limit wait in force (`_wait`) when its reset is still `seen`, and with
    since its refusal's time too, with the older one it superseded: the store's record is
    cleared as of now. A wait a worker holds because the store refused it is not on record,
    so it is never ended here (`_keep_hold`). `also` runs in the same transaction (a call's
    report, which may set a credits pause), whose commit reaches the disk (`_durable`). True
    when the wait ended."""
    with _durable(conn), db.transaction(conn):
        if also is not None:
            also()
        wait = _wait(paths, conn, account)
        ended = (bool(wait.until) and wait.until == seen
                 and (since is None or wait.since == since))
        if ended:
            _set_usage_wait(conn, account, 0.0, 0.0, None, now)
    return ended


def end_wait(paths: StorePaths, conn: sqlite3.Connection, account: str, seen: float,
             since: Optional[float] = None) -> bool:
    """End the account's usage-limit wait for a run the person asked for, when its reset is
    still `seen` and, with since, its refusal was recorded then (`wait_seen`): a wait a worker
    recorded since is kept, even one with the same reset. The worker tries once, and a limit
    still in force sets the wait again. The credits pause is not ended: only the setting does
    that. The jobs an earlier version left waiting for the reset are made due first
    (`_adopt_legacy_wait`): once the wait is gone they could not be told apart, so it stays
    while that cannot be finished. True when it ended."""
    now = time.time()
    if not _adopt_legacy_wait(paths, conn, account, now):
        return False
    return _end_wait(paths, conn, account, seen, now, since=since)


def _reserve_try(paths: StorePaths, conn: sqlite3.Connection, account: str, now: float) -> bool:
    """Take the hourly try of the usage-limit wait in force: the next one is `PROBE_S` away,
    whatever this one settles. False when that cannot be recorded, so the call is not made."""
    try:
        with db.transaction(conn):
            wait = _wait(paths, conn, account)
            db.meta_set(conn, _probe_key(account), json.dumps(
                {"at": now + PROBE_S, "overage": wait.overage, "since": wait.since,
                 "until": wait.until}, sort_keys=True))
        return True
    except sqlite3.Error as exc:
        log(paths, "usage-record-error", reason=type(exc).__name__)
        return False


def _usage_key(account: str) -> str:
    return USAGE_KEY + _account_hash(account)


def plan_usage(conn: sqlite3.Connection, account: str,
               now: Optional[float] = None) -> Optional[dict]:
    """The plan usage calls last reported for the account (`record_limits`): `at`, `status`,
    `resets_at`, `overage` and `billed_until` (a billed call's window, until it resets),
    `overage_status`, and `windows` mapping a window's name to its
    utilization (1.0 is the whole allowance) and reset time. With now, a window that has reset
    since is left out. None when nothing was recorded."""
    try:
        value = json.loads(db.meta_get(conn, _usage_key(account)) or "")
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict) or _number(value.get("at")) is None:
        return None
    windows = value.get("windows")
    kept = {}  # type: Dict[str, list]
    for name, pair in (windows.items() if isinstance(windows, dict) else ()):
        if not isinstance(name, str) or not isinstance(pair, list) or len(pair) != 2:
            continue
        used, reset = _number(pair[0], 0.0, 10.0), _number(pair[1])
        if now is not None and reset is not None and reset <= now:
            continue
        kept[name] = [used, reset]
    value["windows"] = kept
    value["resets_at"] = _number(value.get("resets_at"))
    value["overage"] = value.get("overage") is True
    value["billed_until"] = _number(value.get("billed_until"))
    return value


def shown_usage(paths: StorePaths, conn: sqlite3.Connection, account: str,
                now: float) -> Optional[dict]:
    """The plan usage to show (`plan_usage` with now): "on credits" (`billed_until`) until the
    latest billed window on record resets, whether or not the `credits` setting enforces the
    pause."""
    usage = plan_usage(conn, account, now)
    billed = (usage or {}).get("billed_until") or 0.0
    if usage is None or billed <= now:
        return usage
    return dict(usage, billed_until=billed, overage=True)


def record_limits(conn: sqlite3.Connection, account: str, limits: RateLimits, now: float,
                  hold: Optional[float] = None, billed: Optional[float] = None) -> None:
    """Keep the plan usage a call reported, and with hold the credits pause it starts, in one
    transaction. billed is when the window a billed call drew credits from resets
    (`_billed_until`); an earlier one still running is kept, so the view says "on credits"
    until it ends. A window the call left out keeps its last value until it resets, and one it
    reported without its share keeps the last share while both name the same reset; a pause
    never shortens a longer one. A report newer than `now` on record (one recorded while the
    store refused this one) stays as it is, with only this call's billed window merged in. A
    commit that sets a pause reaches the disk before this returns (`_durable`), as the worker
    then lets its own copy go."""
    with (_durable(conn) if hold is not None else nullcontext()), db.transaction(conn):
        latest = plan_usage(conn, account)
        if latest is not None and (_number(latest.get("at")) or 0.0) > now:
            if billed is not None and billed > (latest["billed_until"] or 0.0):
                latest.update(billed_until=billed, overage=True)
                db.meta_set(conn, _usage_key(account), json.dumps(latest, sort_keys=True))
            if hold is not None:
                _set_hold(conn, account, hold)
            return
        previous = plan_usage(conn, account, now) or {}
        # A window this call left out is carried on only while its reset is known and ahead.
        windows = {name: value for name, value in previous.get("windows", {}).items()
                   if isinstance(value, list) and len(value) == 2 and value[1] is not None}
        for w in limits.windows:
            used, old = w.utilization, windows.get(w.name)
            if (used is None and old is not None and w.resets_at is not None
                    and old[1] == w.resets_at):
                used = old[0]  # the same window, reported without its share
            windows[w.name] = [used, w.resets_at]
        earlier = _number(previous.get("billed_until"))
        if earlier is not None and earlier > now:
            billed = max(billed or 0.0, earlier)
        report = {"at": now, "status": limits.status, "kind": limits.kind,
                  "resets_at": limits.resets_at, "overage": billed is not None,
                  "billed_until": billed, "overage_status": limits.overage_status,
                  "windows": windows}
        db.meta_set(conn, _usage_key(account), json.dumps(report, sort_keys=True))
        if hold is not None:
            _set_hold(conn, account, hold)


def _credits(paths: StorePaths, cfg: Config) -> str:
    """The `credits` setting as the store's configuration has it now; the worker's own copy
    when the file cannot be read."""
    try:
        return load_config(paths.config).credits
    except Exception:
        return cfg.credits


def _billed_until(limits: RateLimits, now: float, unstated: bool = False) -> Optional[float]:
    """When the window a billed call drew credits from resets; None when the call was not
    billed, or every window it was billed in has reset already. A call counts as billed when an
    event says so (`RateLimits.billed`), when it was answered although an event refused the
    plan, or, with `unstated` (the `credits` setting at pause), when an event did not say
    whether it billed (`RateLimits.unstated`). The latest reset among those events wins; one
    whose reset is unknown holds `NO_RESET_HOLD_S` from now."""
    resets = list(limits.billed) + (list(limits.refusals) if limits.answered else [])
    resets += list(limits.unstated) if unstated else []
    if not resets:
        return None
    candidates = [r for r in resets if r is not None]
    if len(candidates) < len(resets):
        candidates.append(now + NO_RESET_HOLD_S)
    until = max(candidates)
    return min(until, now + MAX_DELAY_S) if until > now else None


def _refused_last(conn: sqlite3.Connection, job: jobs.Job) -> bool:
    """True when the job's last try ended at the usage limit (`LIMIT_REASONS`), as
    `handle_failure` marks on its run before the job is published again, or as the worker
    that holds a mark the store refused writes it before it lets the account go
    (`_keep_hold`): recovering a file its requeue could not publish counts no attempt, as the
    requeue would not have. A new try clears the mark (`db.run_started`)."""
    row = conn.execute("SELECT reason FROM runs WHERE job_id = ?", (job.id,)).fetchone()
    return row is not None and row["reason"] in LIMIT_REASONS


def _legacy_wait(conn: sqlite3.Connection, account: str, now: float) -> bool:
    """True when a usage-limit wait an earlier version recorded is in force and still to be
    taken over (`_adopt_legacy_wait`): its reset is ahead, no hourly-try record names it, and
    it is not a credits pause kept for an earlier version (`_mirrored`)."""
    return (cooldown_until(conn, account) > now and _probe_record(conn, account) is None
            and not _mirrored(conn, account))


def _adopt_legacy_wait(paths: StorePaths, conn: sqlite3.Connection, account: str,
                       now: float) -> bool:
    """Take over a usage-limit wait an earlier version recorded (`_legacy_wait`): it kept no
    hourly-try record and set the refused job's own time to the reset. The jobs waiting for
    exactly that reset are made due behind the account's wait first, then the hourly-try
    record is written, allowing a try when the `credits` setting permits one (the refusing
    call's word on extra usage is unknown). An hourly-try record that names another reset
    (`_probe_record`) is not this wait's. True when nothing is left to take over. An adoption
    cut short (a job that could not be read or rewritten, or a record the store refused)
    writes no record and leaves the jobs it did not reach at the reset; the worker stops at
    that wait, and the next session hook's worker takes it up again."""
    until = cooldown_until(conn, account)
    if not _legacy_wait(conn, account, now):
        return True
    queued, done = jobs.queue_scan(paths, account)
    for state, job in queued:
        if state == "pending" and job.not_before == until:
            try:
                made_due = jobs.retry_now(paths, job.id, now)
            except (OSError, ValueError):
                made_due = False  # its rewrite failed: the adoption is taken up again
            done = made_due and done
    if not done:
        return False
    try:
        with db.transaction(conn):
            if cooldown_until(conn, account) == until and _probe_record(conn, account) is None:
                db.meta_set(conn, _probe_key(account), json.dumps(
                    {"at": now, "overage": None, "since": 0.0, "until": until}, sort_keys=True))
    except sqlite3.Error as exc:
        log(paths, "usage-record-error", reason=type(exc).__name__)
        return False
    return True
