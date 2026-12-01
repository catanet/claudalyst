"""Scrubbed, size-rotated JSON-lines log in the store."""

import json
import os
import stat
import time
from pathlib import Path
from typing import Any, Sequence

from claudalyst.locks import Lock
from claudalyst.paths import StorePaths, known_homes
from claudalyst.scrub import scrub

LOG_NAME = "claudalyst.log"
MAX_BYTES = 1024 * 1024
ROTATE_STALE_S = 10.0  # a rotation lock older than this was left by a process that stopped


def _resolved(value: str, home: Sequence[str]) -> str:
    """An absolute path spelled through a link to a home (`/home` a link to `/var/home`) in its
    link-resolved form when that form lies under a home, so the scrub, which knows each home's
    resolved spelling, replaces it; any other value as given, including a path the scrub
    already covers as spelled (`~/.claude` stays so even when it links elsewhere)."""
    if not value or "\n" in value or len(value) > 4096 or not os.path.isabs(value):
        return value
    if scrub(value, home) != value:
        return value
    try:
        real = os.path.realpath(value)
    except (OSError, ValueError):
        return value
    for spelled in home:
        root = spelled.rstrip("/\\")
        if len(root) >= 2 and (real == root or real.startswith(root + os.sep)):
            return real
    return value


def _text(value: str, home: Sequence[str]) -> str:
    return scrub(_resolved(value, home), home)


def _clean(value: Any, home: Sequence[str]) -> Any:
    if isinstance(value, str):
        return _text(value, home)
    if isinstance(value, dict):
        return {_text(str(k), home): _clean(v, home) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v, home) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _text(str(value), home)


def _oversized(target: Path) -> bool:
    """True for a regular file past `MAX_BYTES`; a link or anything else is never rotated."""
    try:
        st = os.lstat(str(target))
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size > MAX_BYTES


def _rotate(folder: Path, target: Path) -> None:
    """Move a log past `MAX_BYTES` to `.1`, under a rotation lock beside it that is never
    waited for: a process that cannot take it leaves the rotation to its holder. The size is
    checked again under the lock, so a log another process has just rotated is not rotated a
    second time over the history it moved. A lock older than `ROTATE_STALE_S`, or whose
    process is gone, is taken over (`locks.Lock`); a holder whose lock was taken over that
    way finds it no longer held right before the move and leaves the rotation to the taker."""
    if not _oversized(target):
        return
    lock = Lock(folder / (LOG_NAME + ".lock"), ROTATE_STALE_S)
    try:
        if not lock.acquire():
            return
    except OSError:
        return
    try:
        if _oversized(target) and lock.held():
            os.replace(str(target), str(folder / (LOG_NAME + ".1")))
    except OSError:
        pass
    finally:
        lock.release()


def log(paths: StorePaths, event: str, **fields: Any) -> None:
    """Append one scrubbed JSON line; rotate past 1 MB (`_rotate`); never raise.

    Nothing is written before the store root exists: this never creates it. The log
    file is created readable by its owner only; anything but a regular file there (a link,
    a named pipe) is left alone and nothing is written.
    """
    try:
        home = known_homes(os.environ)  # the entry points' home and every other one
        record = {"ts": round(time.time(), 3), "event": event}
        record.update(fields)
        line = json.dumps(_clean(record, home), ensure_ascii=False, sort_keys=True)
        if not paths.root.is_dir():
            return
        paths.logs.mkdir(mode=0o700, exist_ok=True)
        target = paths.logs / LOG_NAME
        _rotate(paths.logs, target)
        # Never block or follow a link: a FIFO without a reader fails to open (ENXIO).
        flags = (os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_NONBLOCK", 0))
        fd = os.open(str(target), flags, 0o600)
        try:
            regular = stat.S_ISREG(os.fstat(fd).st_mode)
        except OSError:
            regular = False
        if not regular:
            os.close(fd)
            return
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:
        pass
