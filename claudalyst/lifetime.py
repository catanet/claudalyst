"""The store-lifetime lock: shared by every operation, held exclusively by `purge`.

It lives in a folder beside the store root, never inside it (`lock_dir`), so purge can hold
it through its final step, the removal of the root. Each shared holder is a lock file of its
own (`shared-<token>.lock`, a `locks.Lock`); the exclusive holder is `exclusive.lock`.

The two sides check each other in opposite orders, so at least one of them always sees the
other: a shared holder writes its file and then looks for a live exclusive hold (and backs
off, removing its file, when it finds one); purge takes the exclusive file and then waits, at
most `WAIT_S`, for every live shared file to go. A file whose process is gone (on this host)
or that is older than its stale age is not live and is removed. Purge's own process never
waits for its own shared hold. While it works, purge refreshes the exclusive file
(`ExclusiveHold.refresh`), so a long purge is not judged stale, and right before it removes
the store it refreshes it once more and checks again for shared holders
(`ExclusiveHold.confirm`), so one admitted while the purge was stalled is still seen.

The folder cannot always be made (a read-only parent), and a shared lock file cannot always
be written (a full disk). Purge then refuses: it never runs without the exclusive hold. An
operation that cannot publish its shared hold is refused too, because a purge could remove the
store under it.
"""

import os
import socket
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional

from .locks import Lock, _parse
from .paths import PURGE_STALE_S, StorePaths

SHARED_STALE_S = 24 * 3600.0  # no operation holds the store this long
WAIT_S = 2.0  # how long purge waits for the operations already running to finish
_POLL_S = 0.05
_EXCLUSIVE = "exclusive.lock"
_SHARED_GLOB = "shared-*.lock"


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


def _live(path: Path, stale_after_s: float) -> bool:
    """True when the lock file at `path` is there and not stale."""
    return os.path.lexists(str(path)) and Lock(path, stale_after_s)._judge_stale() is None


def _own(path: Path) -> bool:
    """True when the lock file at `path` was written by this process."""
    text, _ = Lock._read(path)
    record = None if text is None else _parse(text)
    return (record is not None and record["pid"] == os.getpid()
            and record["host"] == socket.gethostname())


def acquire_shared(paths: StorePaths) -> Optional[Callable[[], None]]:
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
        if _live(folder / _EXCLUSIVE, PURGE_STALE_S):
            lock.release()
            return None
        return lock.release
    return None


def _others_live(folder: Path) -> bool:
    """True when a live shared hold of another process is in `folder`; a stale one is removed
    (its process is gone; the name is used once)."""
    waiting = False
    for path in folder.glob(_SHARED_GLOB):
        if _own(path):
            continue
        if _live(path, SHARED_STALE_S):
            waiting = True
            continue
        try:
            path.unlink()
        except OSError:
            waiting = True
    return waiting


class ExclusiveHold:
    """Purge's exclusive hold. Calling it releases it (and removes the folder when nothing
    else is in it)."""

    def __init__(self, lock: Lock, folder: Path) -> None:
        self._lock = lock
        self._folder = folder

    def __call__(self) -> None:
        self._lock.release()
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
    lock = Lock(folder / _EXCLUSIVE, PURGE_STALE_S)
    try:
        if not lock.acquire():
            return None
    except OSError:
        return None
    deadline = time.monotonic() + WAIT_S
    while _others_live(folder):
        if time.monotonic() >= deadline:
            lock.release()
            return None
        time.sleep(_POLL_S)
    return ExclusiveHold(lock, folder)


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
