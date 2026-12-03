"""The store-lifetime lock: shared by every operation, held exclusively by `purge`.

It lives in a folder beside the store root, never inside it (`lock_dir`), so purge can hold
it through its final step, the removal of the root. Each shared holder is a lock file of its
own (`shared-<token>.lock`, a `locks.Lock`); the exclusive holder is `exclusive.lock`. The
folder also keeps what a purge leaves for the user to delete by hand, from just before the
store's database goes until the purge that finishes has named it (`cli._write_left`); that
record keeps the folder in place until then.

The two sides check each other in opposite orders, so at least one of them always sees the
other: a shared holder writes its file and then looks for a live exclusive hold (and backs
off, removing its file, when it finds one); purge takes the exclusive file and then waits, at
most `WAIT_S`, for every live shared file to go. A file whose process is gone (on this host)
or that is older than its stale age is not live and is removed. Only a file found missing is
absent: one that cannot be inspected (a failed `lstat` or read) counts as live, and is never
removed. Purge's own process never waits for its own shared hold. While it works, purge
refreshes the exclusive file (`ExclusiveHold.refresh`), so a long purge is not judged stale,
and right before it removes
the store it refreshes it once more and checks again for shared holders
(`ExclusiveHold.confirm`), so one admitted while the purge was stalled is still seen. A
folder that cannot be listed rules out no shared hold, so purge then refuses.

Past that last check purge refreshes nothing, and a stall there could make its file read as
stale. So for its whole life purge also holds an OS lock, an exclusive `flock` on
`exclusive.held` in the same folder, taken before the exclusive file; a shared holder backs
off while any process holds it. The system drops it when the purge's process ends, so it
never outlives the purge and never expires while it runs. Only where locking is explicitly
unsupported (no `fcntl` module, or a filesystem that answers `EOPNOTSUPP`) are the lock files
alone in charge. Any other failure counts as held: purge refuses when it cannot take the OS
lock, and an operation backs off when it cannot open or check it while a purge may be
running (`_purge_may_hold`: the exclusive file is there and its process is not known to be
gone). Only a missing file means no purge holds it. So the file a refused purge leaves on a
filesystem whose `flock` keeps failing never keeps operations out; such a store cannot be
purged, and is deleted by hand.

The folder cannot always be made (a read-only parent), and a shared lock file cannot always
be written (a full disk). Purge then refuses: it never runs without the exclusive hold. An
operation that cannot publish its shared hold is refused too, because a purge could remove the
store under it.
"""

import fnmatch
import os
import socket
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional

from .locks import _IRREGULAR, _UNSUPPORTED, Lock, _parse, pid_alive
from .paths import PURGE_STALE_S, StorePaths, purge_in_progress

SHARED_STALE_S = 24 * 3600.0  # no operation holds the store this long
WAIT_S = 2.0  # how long purge waits for the operations already running to finish
_POLL_S = 0.05
_EXCLUSIVE = "exclusive.lock"
_HELD = "exclusive.held"  # purge holds an OS lock (`flock`) on it for as long as it runs
_SHARED_GLOB = "shared-*.lock"
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_GONE, _STALE, _LIVE = "gone", "stale", "live"


def lock_dir(paths: StorePaths) -> Path:
    """The lock's folder: beside the physical store root, outside it. It comes from the
    resolved root, so every path that leads to one store (a link, a relative form) shares it."""
    root = Path(os.path.realpath(str(paths.root)))
    return root.parent / (".%s.lifetime" % root.name)


def _ensure(folder: Path) -> bool:
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        return False
    return not folder.is_symlink() and folder.is_dir()


def _judged(path: Path, stale_after_s: float) -> str:
    """`_GONE` when no file is at `path`, `_STALE` when the file there is positively stale
    (`Lock` rules: its process is gone, or it is past its stale age), else `_LIVE`, which
    includes a file that cannot be inspected."""
    try:
        os.lstat(str(path))
    except FileNotFoundError:
        return _GONE
    except OSError:
        return _LIVE
    return _LIVE if Lock(path, stale_after_s)._judge_stale() is None else _STALE


def _unreadable(path: Path) -> bool:
    """True when the lock file at `path` is a regular file whose content cannot be read, or
    cannot be checked at all: its holder cannot be inspected (`Lock` would judge it by its
    age alone)."""
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not stat.S_ISREG(st.st_mode):
        return False
    text, _ = Lock._read(path)
    return text is None or text == _IRREGULAR


def _live(path: Path, stale_after_s: float) -> bool:
    """True unless the lock file at `path` is missing or positively stale."""
    return _judged(path, stale_after_s) == _LIVE


def _own(path: Path) -> bool:
    """True when the lock file at `path` was written by this process."""
    text, _ = Lock._read(path)
    record = None if text is None else _parse(text)
    return (record is not None and record["pid"] == os.getpid()
            and record["host"] == socket.gethostname())


def acquire_shared(paths: StorePaths) -> Optional[Callable[[], object]]:
    """Hold the store shared; the function that releases it, or None, with nothing held, while
    a purge holds it exclusively or when the hold cannot be published."""
    folder = lock_dir(paths)
    for _ in range(3):  # a purge may remove the empty folder between the two steps
        if not _ensure(folder):
            return None
        lock = Lock(folder / ("shared-%s.lock" % uuid.uuid4().hex), SHARED_STALE_S)
        try:
            taken = lock.acquire()
        except OSError:
            taken = False
        if not taken:
            continue
        if _live(folder / _EXCLUSIVE, PURGE_STALE_S) or _os_held(folder):
            lock.release()
            return None
        return lock.release
    return None


def purging(paths: StorePaths) -> bool:
    """True while a purge holds the store or may hold it (its marker, its exclusive lock, or
    the OS lock it takes)."""
    folder = lock_dir(paths)
    return (paths.purging.exists() or _live(folder / _EXCLUSIVE, PURGE_STALE_S)
            or _os_held(folder))


def purge_holds(paths: StorePaths) -> bool:
    """True only on positive evidence that a purge holds the store now: its marker is recent
    (`purge_in_progress`, which ignores one a purge that died left), and a live process holds
    its OS lock, or the record read from its exclusive lock file names a live process on this
    host and the file is not stale. A marker, a file or a folder that cannot be inspected is no
    such evidence, nor a record of another host, whose process cannot be checked, however
    recent: unlike `purging`, which a caller about to touch the store asks, this is for a caller
    deciding whether to give up waiting for it."""
    if not purge_in_progress(paths):
        return False
    folder = lock_dir(paths)
    if _os_held_now(folder):
        return True
    exclusive = folder / _EXCLUSIVE
    text, _ = Lock._read(exclusive)
    record = None if text is None or text == _IRREGULAR else _parse(text)
    return (record is not None and record["host"] in (None, socket.gethostname())
            and pid_alive(record["pid"]) and _judged(exclusive, PURGE_STALE_S) == _LIVE)


def _os_held_now(folder: Path) -> bool:
    """True only when a live process positively holds purge's OS lock (`flock` is refused as
    busy); False when it is free, missing, or cannot be checked."""
    try:
        import fcntl
    except ImportError:
        return False
    try:
        fd = os.open(str(folder / _HELD), os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)  # which also lets go of the shared flock just taken
    return False


def _others_live(folder: Path) -> bool:
    """True when a live shared hold of another process is in `folder`, or when the folder
    cannot be listed, since then no hold can be ruled out. A hold that cannot be inspected (its
    `lstat` or the read of its content fails) is live, however old; only one positively
    judged stale is removed (its process is gone; the name is used once)."""
    try:
        names = os.listdir(str(folder))  # unlike a glob, a listing error is raised
    except OSError:
        return True
    waiting = False
    for name in names:
        if not fnmatch.fnmatchcase(name, _SHARED_GLOB):
            continue
        path = folder / name
        if _own(path):
            continue
        judged = _judged(path, SHARED_STALE_S)
        if judged == _GONE:
            continue
        if judged == _LIVE or _unreadable(path):
            waiting = True
            continue
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            waiting = True
    return waiting


class _OsHold:
    """Purge's OS-held lock: an exclusive `flock` on `exclusive.held` in the lock folder. The
    system drops it when the process ends, so unlike a lock file it never reads as stale while
    the purge lives, however long it stalls. Where there is no `flock` (no `fcntl` module, or
    a filesystem without it) it holds nothing, and the lock files alone guard the store."""

    def __init__(self, path: Path, fd: Optional[int]) -> None:
        self._path = path
        self._fd = fd

    def release(self) -> None:
        """Remove the file while still holding it (when it is still this hold's), then let go."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if _same_file(fd, self._path):
                os.unlink(str(self._path))
        except OSError:
            pass
        finally:
            os.close(fd)


def _same_file(fd: int, path: Path) -> bool:
    held, there = os.fstat(fd), os.lstat(str(path))
    return (held.st_ino, held.st_dev) == (there.st_ino, there.st_dev)


def _take_os_hold(folder: Path) -> Optional[_OsHold]:
    """Take the OS-held lock; None, with nothing held, when another process holds it (a live
    purge), its file cannot be opened, or `flock` fails for a reason other than locking being
    unsupported here (`_UNSUPPORTED`, the only case that holds nothing and goes on)."""
    path = folder / _HELD
    try:
        import fcntl
    except ImportError:
        return _OsHold(path, None)
    for _ in range(3):  # a purge that is letting go removes the file between the two steps
        try:
            fd = os.open(str(path), os.O_RDWR | os.O_CREAT | _NOFOLLOW | _NONBLOCK, 0o600)
        except OSError:
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return None
        except OSError as exc:
            os.close(fd)
            if exc.errno in _UNSUPPORTED:
                return _OsHold(path, None)  # this filesystem has no flock
            return None
        try:
            if _same_file(fd, path):
                return _OsHold(path, fd)
        except OSError:
            pass
        os.close(fd)
    return None


def _os_held(folder: Path) -> bool:
    """True when a live process holds the OS lock (a purge that has not let go), or when that
    cannot be ruled out while a purge may be running (`_purge_may_hold`): the file is there
    but cannot be opened, or `flock` fails for a reason other than locking being unsupported
    here. Only a missing file is no hold."""
    try:
        import fcntl
    except ImportError:
        return False
    try:
        fd = os.open(str(folder / _HELD), os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
    except FileNotFoundError:
        return False  # no purge made it, or the last one removed it
    except OSError:
        return _purge_may_hold(folder)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError as exc:
        return exc.errno not in _UNSUPPORTED and _purge_may_hold(folder)
    finally:
        os.close(fd)  # which also lets go of the shared flock just taken
    return False


def _purge_may_hold(folder: Path) -> bool:
    """False only when no purge can hold the OS lock now: the exclusive lock file is missing,
    or names a process on this host that is gone. A purge writes that file right after it
    takes the OS lock and keeps it until it lets go (a purge stalled past its stale age
    included), and a shared holder admitted before the file is written is seen by the purge's
    wait. A file that cannot be inspected may be a running purge's."""
    path = folder / _EXCLUSIVE
    try:
        os.lstat(str(path))
    except FileNotFoundError:
        return False
    except OSError:
        return True
    text, _ = Lock._read(path)
    record = None if text is None else _parse(text)
    return record is None or record["host"] not in (None, socket.gethostname()) \
        or pid_alive(record["pid"])


class ExclusiveHold:
    """Purge's exclusive hold: the exclusive lock file and the OS-held lock. Calling it
    releases both (and removes the folder when nothing else is in it)."""

    def __init__(self, lock: Lock, folder: Path, os_hold: _OsHold) -> None:
        self._lock = lock
        self._folder = folder
        self._os_hold = os_hold

    def __call__(self) -> None:
        self._lock.release()
        self._os_hold.release()
        try:
            self._folder.rmdir()
        except OSError:
            pass  # a shared holder is starting, or something else is there

    def refresh(self) -> bool:
        """Mark the hold fresh, so a shared acquirer does not judge it stale while purge
        works; False when it is no longer this hold's."""
        return self._lock.refresh()

    def confirm(self) -> bool:
        """Refresh the hold, then check that no other process holds the store shared: True
        when the hold is still this one's and none does. Refreshed first, a shared acquirer
        that publishes its file after the check sees the live exclusive hold and backs off."""
        return self.refresh() and not _others_live(self._folder)


def acquire_exclusive(paths: StorePaths) -> Optional[ExclusiveHold]:
    """Hold the store exclusively, for purge; the hold, or None, with nothing held, when
    another purge holds it, an operation still holds it shared after `WAIT_S`, or the lock
    folder cannot be made."""
    folder = lock_dir(paths)
    if not _ensure(folder):
        return None
    os_hold = _take_os_hold(folder)
    if os_hold is None:
        return None
    lock = Lock(folder / _EXCLUSIVE, PURGE_STALE_S)
    try:
        taken = lock.acquire()
    except OSError:
        taken = False
    if not taken:
        os_hold.release()
        return None
    deadline = time.monotonic() + WAIT_S
    while _others_live(folder):
        if time.monotonic() >= deadline:
            lock.release()
            os_hold.release()
            return None
        time.sleep(_POLL_S)
    return ExclusiveHold(lock, folder, os_hold)


@contextmanager
def shared(paths: StorePaths) -> Iterator[bool]:
    """Hold the store shared for the body: True when held, False while a purge holds it (the
    body then leaves the store alone)."""
    release = acquire_shared(paths)
    try:
        yield release is not None
    finally:
        if release is not None:
            release()
