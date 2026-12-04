"""The job queue: one JSON file per job, moved between folders by atomic rename."""

import hashlib
import json
import math
import os
import re
import stat
import time
import uuid
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import AbstractSet, Any, Callable, Dict, Iterator, List, Optional, Tuple

from claudalyst.fsutil import atomic_write_text, rename_noreplace
from claudalyst.locks import Lock
from claudalyst.log import log
from claudalyst.paths import StorePaths

MAX_JOB_BYTES = 1024 * 1024
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_PENDING_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.json$")
_RUNNING_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.[0-9a-f]{32}\.json$")
_MOVING_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.[0-9a-f]{32}\.moving$")
_NAME_RE = {"pending": _PENDING_NAME, "running": _RUNNING_NAME, "moving": _MOVING_NAME}
# Room for a weekly usage limit's reset (`runner.MAX_RETRY_AFTER`), with a day to spare.
MAX_NOT_BEFORE_AHEAD_S = 8 * 86400.0
# The lock beside a queue file's name that `_publish` holds while it publishes that name
# (`_publish_lock`), so only publishers of one name wait for each other. Its holder keeps it a
# moment; the stale age only frees it after a holder died.
PUBLISH_LOCK = ".publish."
PUBLISH_LOCK_STALE_S = 60.0
_PUBLISH_TRIES = 20  # tries 5 ms apart


@dataclass
class Job:
    """A unit of work. It holds no environment values and no credentials."""
    id: str
    kind: str  # segment | merge | polish
    account: str
    cwd: str
    repo_id: str
    env_tag: str
    created: float = 0.0
    session_id: Optional[str] = None
    transcript_path: Optional[str] = None
    start_offset: int = 0
    end_offset: Optional[int] = None
    hint: Optional[str] = None
    attempts: int = 0
    not_before: float = 0.0
    payload: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Claimed:
    job: Job
    path: Path  # running/<id>.<token>.json, unique to this claim
    token: str = ""


def segment_job_id(session_id: str, start_offset: int, generation: int = 0) -> str:
    """The id of the segment job for a session's range starting at `start_offset`: the same
    range always has the same id, so a capture repeated after a crash finds its own job.
    `generation` counts the session's ledger resets, so that the range from the start of a
    transcript that shrank does not take the id of the first job. A job that reports a shrink
    has the id of the range from the same offset, which the worker records no run for
    (`worker.common._shrink_report`), and the run 0.2.0 records for one is no receipt
    (`worker.common._legacy_shrink_run`), so the range later queued under that id runs. A
    capture queued while that id is taken in pending/ gets a generated one (`enqueue`): which
    generation a job belongs to is read from its payload (`job_generation`), and from its first
    id (`first_id`) only for a job that carries none."""
    text = "%s:%d" % (session_id, start_offset)
    if generation:
        text += ":%d" % generation
    digest = hashlib.sha256(text.encode("utf-8", errors="surrogateescape")).hexdigest()
    return "seg-" + digest[:32]


def job_generation(job: Job) -> Optional[int]:
    """The ledger generation a capture measured a segment job's range under (its payload's
    `generation`), which every requeue, recovery and fresh id keeps, as they keep the payload.
    None for a job that carries none, queued by 0.2.0 or before this field: its first id then
    tells (`first_id`, `segment_job_id`). A job file whose field is there but is not a
    non-negative int is a bad job (`_from_dict`), never read as one that carries none."""
    value = job.payload.get("generation")
    return value if isinstance(value, int) and _is_int(value) and value >= 0 else None


def first_id(job: Job) -> str:
    """The id a segment job that carries no generation was queued under: its payload's
    `first_id`, which a move that gives it a fresh id records first (`_move_to_pending`), else
    its id. The checks that judge such a job by its id read this one, so a fresh id never
    hides the generation its first id tells."""
    value = job.payload.get("first_id")
    return value if isinstance(value, str) else job.id


def new_job_id(now: Optional[float] = None) -> str:
    """A time-ordered id made only of digits, hex digits and a dash."""
    stamp = int((time.time() if now is None else now) * 1000)
    return "%013d-%s" % (max(stamp, 0), uuid.uuid4().hex[:12])


def _is_num(value: Any) -> bool:
    try:
        return (not isinstance(value, bool) and isinstance(value, (int, float))
                and math.isfinite(value))
    except OverflowError:
        return False


MAX_INT_FIELD = 2 ** 53


def _is_int(value: Any) -> bool:
    return (isinstance(value, int) and not isinstance(value, bool)
            and abs(value) <= MAX_INT_FIELD)


def _from_dict(data: Any) -> Job:
    """Build a Job; ValueError for any content that is not a valid job."""
    if not isinstance(data, dict):
        raise ValueError("job is not an object")
    known = {f.name for f in fields(Job)}
    try:
        job = Job(**{k: v for k, v in data.items() if k in known})
    except TypeError as exc:
        raise ValueError("missing field") from exc
    for name in ("id", "kind", "account", "cwd", "repo_id", "env_tag"):
        if not isinstance(getattr(job, name), str):
            raise ValueError("bad " + name)
    if not _SAFE_ID.match(job.id):
        raise ValueError("bad id")
    for name in ("created", "not_before"):
        if not _is_num(getattr(job, name)):
            raise ValueError("bad " + name)
    for name in ("start_offset", "attempts"):
        if not _is_int(getattr(job, name)):
            raise ValueError("bad " + name)
    if job.end_offset is not None and not _is_int(job.end_offset):
        raise ValueError("bad end_offset")
    for name in ("session_id", "transcript_path", "hint"):
        value = getattr(job, name)
        if value is not None and not isinstance(value, str):
            raise ValueError("bad " + name)
    if not isinstance(job.payload, dict):
        raise ValueError("bad payload")
    if "generation" in job.payload and job_generation(job) is None:
        raise ValueError("bad generation")
    return job


def _id_of(path: Path) -> str:
    """The job id a queue file name claims: the part before the first dot."""
    return path.name.split(".", 1)[0]


def _load(path: Path, check_name: bool = True) -> Job:
    """Read a job file. ValueError means the content is bad; OSError means try later."""
    info = os.lstat(str(path))
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("not a regular file")
    if info.st_size > MAX_JOB_BYTES:
        raise ValueError("job file too large")
    try:
        job = _from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (RecursionError, OverflowError) as exc:
        raise ValueError("unparsable content") from exc
    if check_name and job.id != _id_of(path):
        raise ValueError("name does not match id")
    # The file's modification time is when it was written: a time claimed beyond it
    # cannot be true, and the cap stays the same on every later load.
    job.not_before = min(job.not_before, info.st_mtime + MAX_NOT_BEFORE_AHEAD_S)
    job.created = min(job.created, info.st_mtime)
    return job


def _dump(job: Job) -> str:
    return json.dumps(asdict(job), sort_keys=True)


def _set_aside(paths: StorePaths, path: Path, why: str) -> None:
    """Move an unusable job file out of the queue and log it."""
    try:
        paths.jobs_bad.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.replace(str(path), str(paths.jobs_bad / (uuid.uuid4().hex[:12] + ".json")))
    except OSError:
        pass
    log(paths, "job_unreadable", reason=why)


def _list(paths: StorePaths, folder: Path, kind: str, repair: bool = True,
          missed: Optional[List[Path]] = None,
          gone: Optional[List[Path]] = None) -> List[Path]:
    """Regular files of the right shape for this folder. A *.json file with any other
    name is set aside; a link, FIFO, temporary or foreign file is never opened. A folder or
    file that cannot be read now is skipped, and added to `missed` when given; a file moved
    away meanwhile is skipped, and added to `gone` when given."""
    found = []
    try:
        names = sorted(folder.iterdir())
    except FileNotFoundError:
        return []
    except OSError:
        if missed is not None:
            missed.append(folder)
        return []
    suffix = ".moving" if kind == "moving" else ".json"
    for p in names:
        if p.suffix != suffix:
            continue
        try:
            if not stat.S_ISREG(os.lstat(str(p)).st_mode):
                continue
        except FileNotFoundError:
            if gone is not None:
                gone.append(p)
            continue
        except OSError:
            if missed is not None:
                missed.append(p)
            continue
        if _NAME_RE[kind].match(p.name):
            found.append(p)
        elif repair and kind != "moving":
            _set_aside(paths, p, "unexpected name")
    return found


def _scan(paths: StorePaths, folder: Path, kind: str, repair: bool = True,
          missed: Optional[List[Path]] = None,
          gone: Optional[List[Path]] = None) -> Iterator[Tuple[Path, Job]]:
    """Yield (path, job) for each valid job file. A file with bad content is set aside;
    one that cannot be read right now is skipped and left for the next round, and added to
    `missed` when given, and one moved away after it was listed is added to `gone` when given
    (`_list`)."""
    for path in _list(paths, folder, kind, repair, missed, gone):
        try:
            yield path, _load(path, check_name=kind != "moving")
        except ValueError as exc:  # includes JSON and encoding errors
            if repair:
                _set_aside(paths, path, type(exc).__name__)
        except FileNotFoundError:
            if gone is not None:
                gone.append(path)
            continue
        except OSError:
            if missed is not None:
                missed.append(path)
            continue


def _hold_publish(target: Path) -> Lock:
    """Hold the lock for publishing `target` (`_publish_lock`); OSError when it stays busy."""
    lock = Lock(_publish_lock(target), PUBLISH_LOCK_STALE_S)
    for _ in range(_PUBLISH_TRIES):
        if lock.acquire():
            return lock
        time.sleep(0.005)
    raise OSError("the queue's publish lock is busy")


def _publish(src: Path, target: Path, held: bool = False) -> bool:
    """Make src's content appear as target without replacing an existing target.
    False when target exists. Every publisher holds a lock named for target (`_publish_lock`),
    so two publishers of one name never both succeed, even when only one can make hard links.
    Without them it renames with the system's no-replace rename (`rename_noreplace`), so even
    a 0.2.0 or 0.3.0 publisher, which takes no lock, keeps a file it wrote first; where the
    system has none, it checks for target and then uses os.replace. The source is consumed
    by either rename. OSError, with nothing published, when that lock stays busy; with
    `held`, the caller holds it already (`_hold_publish`). Otherwise the source stays and the
    caller removes it."""
    lock = None if held else _hold_publish(target)
    try:
        try:
            os.link(str(src), str(target))
            return True
        except FileExistsError:
            return False
        except OSError:
            pass
        renamed = rename_noreplace(src, target)
        if renamed is not None:
            return renamed
        if target.exists():
            return False
        os.replace(str(src), str(target))
        return True
    finally:
        if lock is not None:
            lock.release()


def _publish_lock(target: Path) -> Path:
    """The lock file for publishing `target`: a dot file beside it, named for it, that no
    queue scan reads (`_list`)."""
    return target.parent / (PUBLISH_LOCK + target.name + ".lock")


def _unique(prefix: str) -> str:
    return prefix + "." + uuid.uuid4().hex


def enqueue(paths: StorePaths, job: Job) -> Path:
    """Write the job file atomically into pending/ and return its path.

    Sets job.id: an id that is not a plain token, or that already exists in pending/,
    is replaced by a generated one, so a file name comes only from code and no pending
    job is overwritten."""
    if not isinstance(job.id, str) or not _SAFE_ID.match(job.id):
        job.id = new_job_id()
    if not job.created:
        job.created = time.time()
    paths.jobs_pending.mkdir(parents=True, exist_ok=True, mode=0o700)
    for _ in range(8):
        target = paths.jobs_pending / (job.id + ".json")
        staging = paths.jobs_pending / (_unique(job.id) + ".tmp")
        atomic_write_text(staging, _dump(job))
        published = False
        try:
            published = _publish(staging, target)
        finally:
            _remove(staging)
        if published:
            return target
        job.id = new_job_id()
    raise OSError("could not enqueue job")


def claim(paths: StorePaths, account: str, now: float,
          prefer: AbstractSet[str] = frozenset()) -> Optional[Claimed]:
    """Move the oldest eligible job of this account to running/, an eligible job named in
    `prefer` before any other; None when none is left."""
    eligible = [(job.id not in prefer, job.created, path.name, path, job)
                for path, job in _scan(paths, paths.jobs_pending, "pending")
                if job.account == account and job.not_before <= now]
    eligible.sort(key=lambda entry: entry[:3])
    paths.jobs_running.mkdir(parents=True, exist_ok=True, mode=0o700)
    for _other, _created, _name, path, scanned in eligible:
        job_id = scanned.id
        token = uuid.uuid4().hex
        target = paths.jobs_running / ("%s.%s.json" % (job_id, token))
        try:
            # The running age counts from the claim. Stamping before the rename means
            # a loser of the race finds the file already gone.
            os.utime(str(path), (now, now))
            os.replace(str(path), str(target))
        except OSError:
            continue
        try:
            job = _load(target)
            job.created = min(job.created, scanned.created)  # keep the caps from pending
            job.not_before = min(job.not_before, scanned.not_before)
            return Claimed(job, target, token)
        except ValueError as exc:
            _set_aside(paths, target, type(exc).__name__)
        except OSError:  # unreadable for the moment: back to pending for a later round
            try:
                if _publish(target, path):
                    _remove(target)
            except OSError:
                pass  # gone meanwhile, or the publish lock stayed busy: recovery takes it
    return None


def _own(c_path: Path, folder: Optional[Path] = None) -> Optional[Path]:
    """Take exclusive hold of a queue file under a name stamped with the wall clock."""
    mine = (folder or c_path.parent) / ("%s.%s.moving" % (_id_of(c_path), uuid.uuid4().hex))
    try:
        stamp = time.time()
        os.utime(str(c_path), (stamp, stamp))
        os.rename(str(c_path), str(mine))
    except OSError:
        return None
    return mine


def _move_to_pending(paths: StorePaths, held: Path, job: Job,
                     locked: bool = False) -> Optional[Path]:
    """Publish the job from its owned file into pending/ without replacing a pending
    job of the same id. A running job gets a fresh id on collision; a segment job that
    carries no generation records the id it had first (`first_id`). A reschedule
    keeps the published copy and returns None. The new content is written to a
    temporary file first; only then is ownership confirmed by renaming the held
    file to a name nobody else knows (OSError if the claim was lost meanwhile), the
    content put in place and the file linked into pending. The held path is never
    re-created. A stall of more than max_age_s inside the few calls after the
    confirmation is the one gap left. With `locked`, the caller holds the publish lock of the
    job's pending name (`_hold_publish`), which it keeps as a pending job keeps its id."""
    mine = None  # type: Optional[Path]
    for _ in range(8):
        staging = held.with_name("%s.%s.tmp" % (_id_of(held), uuid.uuid4().hex))
        try:
            atomic_write_text(staging, _dump(job))
            stamp = time.time()
            if mine is None:
                os.utime(str(held), (stamp, stamp))
                mine = held.with_name("%s.%s.moving" % (_id_of(held), uuid.uuid4().hex))
                os.rename(str(held), str(mine))
            else:
                os.utime(str(mine), (stamp, stamp))
            os.replace(str(staging), str(mine))
        finally:
            _remove(staging)
        target = paths.jobs_pending / (job.id + ".json")
        if _publish(mine, target, held=locked):
            _remove(mine)
            return target
        if held.parent == paths.jobs_pending:
            _remove(mine)
            return None
        if job.kind == "segment" and job_generation(job) is None and "first_id" not in job.payload:
            job.payload = dict(job.payload, first_id=job.id)  # what tells its generation
        job.id = new_job_id()
    raise OSError("could not move job to pending")


def reclaim_stale(paths: StorePaths, now: float, max_age_s: float,
                  max_attempts: Optional[int] = None,
                  on_drop: Optional[Callable[[Job], None]] = None,
                  is_final: Optional[Callable[[Job], bool]] = None,
                  is_free: Optional[Callable[[Job], bool]] = None) -> int:
    """Return running jobs older than max_age_s to pending/, counting an attempt for
    each; with max_attempts, a job that exceeds it is dropped. An owned (.moving) file
    in running/ older than max_age_s is recovered the same way. An owned file in pending/
    is an interrupted reschedule and becomes eligible without using an attempt, unless
    its published copy already carries the work. A job
    to drop that has another file running, being moved or pending (`_queued_besides`) is not
    dropped: that file carries it, and the stale one is removed. A leftover name for the very
    file being dropped is not another file: the drop is recorded, and the leftover is removed
    as final when it goes stale.
    Returns how many were put back. now is the caller's clock, the same one claim() was
    given; owned and temporary files are stamped and judged with the wall clock.

    A job that `is_final` recognizes is removed without using another attempt, and one that
    `is_free` recognizes (its last try ended at the usage limit) is put back without one.
    `on_drop` records a drop's outcome before the job's last file is removed; when it
    raises, the file stays owned, and a later call recovers it and drops it again, so
    `on_drop` must be idempotent."""
    moved = 0
    candidates = (_list(paths, paths.jobs_running, "running")
                  + _list(paths, paths.jobs_running, "moving")
                  + _list(paths, paths.jobs_pending, "moving"))
    wall = time.time()
    for path in candidates:
        try:
            info = os.lstat(str(path))
            if path.suffix == ".moving":
                if info.st_nlink > 1:  # already linked into pending: only the leftover
                    _remove(path)
                    continue
                if wall - info.st_mtime <= max_age_s:  # owned files carry wall-clock stamps
                    continue
            elif now - info.st_mtime <= max_age_s:
                continue
        except OSError:
            continue
        held = _own(path)
        if held is None:
            continue
        try:
            job = _load(held, check_name=False)
        except ValueError as exc:
            _set_aside(paths, held, type(exc).__name__)
            continue
        except OSError:
            continue
        if is_final is not None and is_final(job):
            _remove(held)
            continue
        rescheduling = path.parent == paths.jobs_pending
        if rescheduling:
            copy = _queued_besides(paths, job.id, held)
            if copy is not None:
                if copy.suffix == ".json":
                    _remove(held)
                    continue
                # Let a worker's requeue or another live reschedule publish first.
                try:
                    if copy.parent == paths.jobs_running or wall - copy.lstat().st_mtime <= max_age_s:
                        continue
                except OSError:
                    continue
            job.not_before = min(job.not_before, now)
        elif is_free is None or not is_free(job):
            job.attempts += 1
        if not rescheduling and max_attempts is not None and job.attempts > max_attempts:
            if _queued_besides(paths, job.id, held, other_file=True):  # the copy runs, and decides the drop
                _remove(held)
                continue
            if on_drop is not None:
                try:
                    on_drop(job)
                except Exception:
                    log(paths, "job-lost", job=job.id, step="drop")
                    continue
            log(paths, "job_dropped", job=job.id, kind=job.kind, reason="retries-exhausted")
            _remove(held)
            continue
        try:
            if _move_to_pending(paths, held, job) is not None:
                moved += 1
        except OSError:
            continue
    for folder in (paths.jobs_pending, paths.jobs_running):
        try:
            for p in folder.iterdir():
                if p.suffix == ".tmp" and wall - os.lstat(str(p)).st_mtime > max_age_s:
                    _remove(p)
        except OSError:
            continue
    return moved


def _remove(path: Path) -> bool:
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def finish(paths: StorePaths, c: Claimed) -> bool:
    """Remove the claim's running file; False when the claim was lost to a reclaim."""
    return _remove(c.path)


def requeue(paths: StorePaths, c: Claimed, not_before: float, count_attempt: bool) -> bool:
    """Put the job back in pending/ for the same account, eligible at not_before.
    False, changing nothing, when the claim was lost to a reclaim; also False when a
    later step fails, in which case the owned file stays in running/ for reclaim_stale
    to restore."""
    held = _own(c.path)
    if held is None:
        return False
    job = replace(c.job, not_before=not_before,
                  attempts=c.job.attempts + (1 if count_attempt else 0))
    try:
        _move_to_pending(paths, held, job)
    except OSError:
        return False
    c.job = job
    return True


def drop(paths: StorePaths, c: Claimed, reason: str) -> bool:
    """Log and remove the claim's running file; False when the claim was lost."""
    if not _remove(c.path):
        return False
    log(paths, "job_dropped", job=c.job.id, kind=c.job.kind, reason=reason)
    return True


def queued_jobs(paths: StorePaths, account: Optional[str],
                strict: bool = False) -> List[Tuple[str, Job]]:
    """The account's queued jobs as ("pending" or "running", job), oldest first. A file that
    cannot be read now is left out (`queue_scan`), or with strict raises OSError."""
    found, whole = queue_scan(paths, account)
    if strict and not whole:
        raise OSError("the queue could not be read in full")
    return found


def queue_scan(paths: StorePaths, account: Optional[str], moving: bool = False,
               stamps: Optional[Dict[str, float]] = None
               ) -> Tuple[List[Tuple[str, Job]], bool]:
    """The account's queued jobs (`queued_jobs`), and whether the whole queue was read. A
    folder or job file that cannot be read now may hold a job of the account, so the list is
    then incomplete: what it holds is known, and it never shows the queue empty. A job held
    in a `.moving` file, by a reschedule in progress or one that was interrupted, counts as
    running, or with `moving` as "moving", told apart from a running claim. Each job shows
    once, where the scan last found it (`_scan_order`). With `stamps`, a job shown in a claim
    file (running, or `.moving` in either folder) gets that file's time: the claim, or the
    last stamp of its worker or of `_own`, so the file is recovered once older than its age
    (`reclaim_stale`); 0 when that time cannot be read now."""
    found = {}
    missed = []  # type: List[Path]
    for folder, kind in _scan_order(paths) + ((paths.jobs_running, "running"),):
        state = kind if kind == "pending" or (moving and kind == "moving") else "running"
        for path, job in _scan(paths, folder, kind, repair=False, missed=missed):
            if account is None or account == job.account:
                found[job.id] = (state, job)
                if stamps is not None and kind != "pending":
                    try:
                        stamps[job.id] = os.lstat(str(path)).st_mtime
                    except OSError:
                        stamps[job.id] = 0.0  # moved on meanwhile: a worker looks now
    return sorted(found.values(), key=lambda entry: (entry[1].created, entry[1].id)), not missed


def retry_now(paths: StorePaths, job_id: str, now: float) -> bool:
    """Make the pending job due at `now`, keeping its attempts. False when it is not pending
    or cannot be moved now (any OSError): it is then not made due, so a caller making several
    jobs due goes on. Its publish lock (`_hold_publish`) is held before the file is touched,
    so one that stays busy changes nothing; a move cut short after that is left for recovery
    (`reclaim_stale`). A file damaged since it was listed is set aside as bad, and False
    returned."""
    if not _PENDING_NAME.fullmatch(job_id + ".json"):
        return False
    path = paths.jobs_pending / (job_id + ".json")
    try:
        lock = _hold_publish(path)
    except OSError:
        return False
    try:
        held = _own(path)
        if held is None:
            return False
        try:
            job = _load(held)
            job.not_before = now
            return _move_to_pending(paths, held, job, locked=True) is not None
        except ValueError as exc:
            _set_aside(paths, held, type(exc).__name__)
            return False
        except OSError:
            return False
    finally:
        lock.release()


def _find(paths: StorePaths, match: Callable[[Job], bool], may_hold: Callable[[Path], bool],
          missed: Optional[List[Path]]) -> Optional[Job]:
    """The first queued job `match` accepts, pending, being moved or running, else None. The
    folders are scanned running, moving, pending, moving, pending and running again: every
    move a job makes (requeued from running, taken aside and put back in pending by
    `retry_now`, claimed from pending) goes from a folder the scan reads to one it reads later,
    so a job that makes one move during the scan is still seen, and so is one a whole
    `retry_now` takes out of pending and back while the pending pass reads it. A folder or file
    that cannot be read now and that `may_hold` such a job is added to `missed`, and so is a
    listed file that `may_hold` it and is moved away before it is read: a job that makes more
    moves than the passes follow may then be held elsewhere, so the lookup is not a clean miss
    (`hook._published_through` defers a skip from there)."""
    unread = []  # type: List[Path]
    again = ((paths.jobs_pending, "moving"), (paths.jobs_pending, "pending"),
             (paths.jobs_running, "running"))
    for folder, how in _scan_order(paths) + again:
        for _p, job in _scan(paths, folder, how, missed=unread, gone=unread):
            if match(job):
                return job
    if missed is not None:
        missed.extend(path for path in unread if may_hold(path))
    return None


def find_queued(paths: StorePaths, job_id: str,
                missed: Optional[List[Path]] = None) -> Optional[Job]:
    """The job with this id when it is pending, being moved or running, else None, scanned so
    that a job moved during the scan is still seen (`_find`).
    A folder or file that cannot be read now, or a listed file moved away before it is read,
    which may hold that job, is added to `missed`:
    a `.moving` file (its content's id is not bound to its name) or a pending or running file
    named for this id. A pending or running file named for another id never holds it, as
    `_load` refuses a name that differs from the id inside, so it is not added."""
    return _find(paths, lambda job: job.id == job_id,
                 lambda path: _id_of(path) == job_id
                 or not (_PENDING_NAME.match(path.name) or _RUNNING_NAME.match(path.name)),
                 missed)


def find_segment(paths: StorePaths, session_id: str, start: int, generation: int,
                 missed: Optional[List[Path]] = None) -> Optional[Job]:
    """The queued segment job of a session's range from `start` that a capture measured under
    this ledger generation, pending, being moved or running, else None (`_find`): one that
    carries this generation (`job_generation`), under its own id (`segment_job_id`) or a
    generated one, as a capture gives it when its own id is taken, never one carrying another;
    for a job that carries none (queued by 0.2.0), the one whose first id (`first_id`) is its
    own id, as the worker judges it (`pipeline.stale_generation`). A shrink report from
    `start` (a range that ends before it starts) is not it. A folder or file that cannot be
    read now, or a listed file moved away before it is read, that could hold it is added to
    `missed`: one named for its own id, or for no
    segment id (a generated id, whose job may be any); a file named for another segment id
    holds only that range's job, or one moved from it under a fresh id."""
    own = segment_job_id(session_id, start, generation)

    def match(job: Job) -> bool:
        if not (job.kind == "segment" and job.session_id == session_id
                and job.start_offset == start and job.end_offset is not None
                and job.end_offset > start):
            return False
        carried = job_generation(job)
        return first_id(job) == own if carried is None else carried == generation

    return _find(paths, match,
                 lambda path: _id_of(path) == own or not _id_of(path).startswith("seg-"),
                 missed)


def id_taken(paths: StorePaths, job_id: str) -> bool:
    """True when a queue file is named for this id: pending, claimed by a worker (running), held
    by a move (`.moving`) or being written, or when a queue folder cannot be read now, so that
    no such file can be ruled out. pending/ is read before running/, so a job claimed during
    the check is still seen; one requeued during it reaches pending/, where `enqueue` finds it."""
    for folder in (paths.jobs_pending, paths.jobs_running):
        try:
            names = os.listdir(str(folder))
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if any(name.split(".", 1)[0] == job_id for name in names):
            return True
    return False


def has_pending_file(paths: StorePaths) -> bool:
    """True when the queue holds a job file of any account: one pending, or one held in a
    claim file (running, or `.moving` in either folder), such as one whose requeue failed, which
    only a worker's recovery puts back (`reclaim_stale`, which judges its age and owner). It
    stops at the first one and reads, sorts and sets aside nothing, so its cost does not grow
    with the backlog; the account is not in the file name, so a worker it starts may find
    nothing of its own."""
    for folder, names in ((paths.jobs_pending, (_PENDING_NAME, _MOVING_NAME)),
                          (paths.jobs_running, (_RUNNING_NAME, _MOVING_NAME))):
        try:
            with os.scandir(str(folder)) as entries:
                for entry in entries:
                    if not any(name.fullmatch(entry.name) for name in names):
                        continue
                    try:
                        if entry.is_file(follow_symlinks=False):
                            return True
                    except OSError:
                        continue  # this entry cannot be told now: the next may still count
        except OSError:
            continue
    return False


def pending_count(paths: StorePaths, account: str) -> int:
    return sum(1 for _p, job in _scan(paths, paths.jobs_pending, "pending")
               if job.account == account)


def _scan_order(paths: StorePaths) -> Tuple[Tuple[Path, str], ...]:
    """The folders of a queue-wide scan, in the order a job travels when it goes back to the
    queue (running, then moving, then pending), so a job requeued during the scan is seen in
    whichever folder the scan has reached."""
    return ((paths.jobs_running, "running"), (paths.jobs_running, "moving"),
            (paths.jobs_pending, "moving"), (paths.jobs_pending, "pending"))


def _file_of(path: Path) -> Optional[Tuple[int, int]]:
    try:
        info = os.lstat(str(path))
    except OSError:
        return None
    return info.st_dev, info.st_ino


def _queued_besides(paths: StorePaths, job_id: str, held: Path,
                    other_file: bool = False) -> Optional[Path]:
    """Another file carrying this job, preferring a published copy, then a worker's move.
    With other_file, another name for held's own file, such as the owned name a publication
    left behind, does not count: it carries nothing held does not."""
    own = _file_of(held) if other_file else None
    moving = None
    for folder, how in _scan_order(paths) + ((paths.jobs_running, "running"),):
        for path, job in _scan(paths, folder, how):
            if job.id != job_id or path == held or own is not None and _file_of(path) == own:
                continue
            if how != "moving":
                return path
            if moving is None or folder == paths.jobs_running:
                moving = path
    return moving


def _has_job(paths: StorePaths, account: Optional[str], kind: str, key: str) -> bool:
    for folder, how in _scan_order(paths):
        for _p, job in _scan(paths, folder, how):
            if ((account is None or job.account == account) and job.kind == kind
                    and job.payload.get("key") == key):
                return True
    return False


def has_pending(paths: StorePaths, account: str, kind: str, key: str) -> bool:
    """True when a job of this account, kind and key is running, being moved or pending.
    The folders are scanned in that order, so a job that goes back to the queue during the
    scan is still seen; a job claimed during it can be missed."""
    return _has_job(paths, account, kind, key)


def has_pending_any(paths: StorePaths, kind: str, key: str) -> bool:
    """Like `has_pending`, for a job of any account."""
    return _has_job(paths, None, kind, key)


def earlier_jobs(paths: StorePaths, session_id: str, start_offset: int,
                 exclude_id: str, missed: Optional[List[Path]] = None) -> List[Job]:
    """The other jobs of this session that start before start_offset and are running, being
    moved or pending. The folders are scanned running, moving, pending and running again, so
    a job that goes back to the queue during the scan is still seen, and so is one claimed
    during the pending pass. A file that cannot be read now, which may hold such a job, is
    added to `missed`."""
    found = {}  # type: Dict[str, Job]
    for folder, how in _scan_order(paths) + ((paths.jobs_running, "running"),):
        for _p, job in _scan(paths, folder, how, missed=missed):
            if (job.session_id == session_id and job.id != exclude_id
                    and job.start_offset < start_offset):
                found.setdefault(job.id, job)
    return list(found.values())
