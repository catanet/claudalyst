"""Lock files created with O_CREAT | O_EXCL, taken over when stale or abandoned."""

import hashlib
import json
import math
import os
import re
import socket
import stat
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple


def pid_alive(pid: int) -> bool:
    """True when a process with this id exists (possibly owned by another user)."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":
        if pid >= 2 ** 32:
            return False
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5  # access denied: it exists
        try:
            code = wintypes.DWORD()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    if pid >= 2 ** 31:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


class LockBusy(Exception):
    """The lock is held by a live, recent owner."""


_IRREGULAR = "\x00irregular"  # stands for the content of a link, FIFO or folder
_MAX_LOCK_BYTES = 4096


def _parse(text: str) -> Optional[Dict[str, Any]]:
    """The fields of a lock's content, or None when it is not a usable lock record.
    "time" is None when it is missing or not a finite number."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError, OverflowError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return None
    try:
        when = float(data["time"])
        if not math.isfinite(when):
            when = None  # type: ignore[assignment]
    except (KeyError, TypeError, ValueError, OverflowError):
        when = None  # type: ignore[assignment]
    token = data.get("token")
    return {"pid": pid, "time": when, "host": data.get("host"),
            "token": token if isinstance(token, str) else None}


class Lock:
    """An exclusive lock held as a file created with O_CREAT | O_EXCL.

    The file records the host, pid, time and an owner token. A lock is stale when its
    pid is gone (judged only for a lock written on this host) or when the newer of its
    recorded time and its modification time is older than stale_after_s. A holder that
    outlives that keeps the lock fresh with refresh(), which only touches the file's
    modification time. A time that is not finite or lies more than stale_after_s ahead,
    and content that is not a lock record (including a link, FIFO or folder, which are
    never read for long), are judged by modification time alone.

    Nothing is deleted by path alone: a stale lock and a lock being released are first
    renamed to a name only the caller knows, and the renamed file is checked before it is
    removed; a file that turns out not to be the expected one is linked back. Among
    processes that judged the same stale lock, a claim file named for the lock's content
    and holding the taker's token lets only one of them proceed; a taker that finds the
    lock changed removes its own claim the same way.

    Gaps that file operations cannot close, so a holder that writes shared state
    should check held() first:
    - a put-back (os.link) that fails because a third process created the lock between
      the rename away and the link;
    - a taker stalled between its claim-file check and its os.rename for longer than the
      sweep limit, while a new owner takes the lock;
    - refresh() between its held() check and its os.utime, when a takeover lands there;
    - release() reading an empty path in the middle of another process's put-back; it
      looks once more after a short pause.
    """

    def __init__(self, path: Path, stale_after_s: float,
                 clock: Callable[[], float] = time.time,
                 notify: Optional[Callable[[str], None]] = None) -> None:
        self.path = Path(path)
        self.stale_after_s = stale_after_s
        self.clock = clock
        self._notify = notify  # called once if the lock path is a folder
        self._notified = False
        self._token = None  # type: Optional[str]

    def _payload(self) -> str:
        return json.dumps({"host": socket.gethostname(), "pid": os.getpid(),
                           "time": self.clock(), "token": self._token})

    def _side(self, suffix: str) -> Path:
        return self.path.with_name("%s.%s.%s" % (self.path.name, uuid.uuid4().hex, suffix))

    @staticmethod
    def _read(path: Path) -> Tuple[Optional[str], Optional[float]]:
        """(content, mtime) read without blocking or following links; (None, None) when
        absent or unreadable; (_IRREGULAR, mtime) for anything but a regular file."""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(str(path), flags)
        except OSError:
            try:  # a link, socket or file this user cannot read: known only by its age
                return _IRREGULAR, os.lstat(str(path)).st_mtime
            except OSError:
                return None, None
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return _IRREGULAR, info.st_mtime
            data = os.read(fd, _MAX_LOCK_BYTES)
            return data.decode("utf-8", "replace"), info.st_mtime
        except OSError:
            return None, None
        finally:
            os.close(fd)

    def _judge_stale(self) -> Optional[Tuple[str, float]]:
        """The lock's exact content and modification time when it is stale; None when
        it is live or unreadable. A folder at the path is never judged stale."""
        try:
            info = os.lstat(str(self.path))
        except OSError:
            return None
        if stat.S_ISDIR(info.st_mode):
            if self._notify is not None and not self._notified:
                self._notified = True
                self._notify("lock path is a folder")
            return None
        text, mtime = self._read(self.path)
        if text is None or mtime is None:
            return None
        now = self.clock()
        record = None if text == _IRREGULAR else _parse(text)
        # By modification time alone, a time too far in the future counts as stale too.
        by_mtime = abs(now - mtime) > self.stale_after_s
        if record is None:
            return (text, mtime) if by_mtime else None
        if record["host"] in (None, socket.gethostname()) and not pid_alive(record["pid"]):
            return (text, mtime)
        when = record["time"]
        if when is None or when > now + self.stale_after_s:
            return (text, mtime) if by_mtime else None
        newest = max(when, mtime) if mtime <= now else when
        return (text, mtime) if now - newest > self.stale_after_s else None

    def _put_back(self, moved: Path) -> None:
        """Return a file that was not ours to remove, unless the path was re-created."""
        try:
            os.link(str(moved), str(self.path))
        except OSError:
            pass
        try:
            moved.unlink()
        except OSError:
            pass

    def _create(self) -> bool:
        try:
            fd = os.open(str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        made = None  # type: Optional[os.stat_result]
        try:
            made = os.fstat(fd)
            data = self._payload().encode("utf-8")
            done = 0
            while done < len(data):
                done += os.write(fd, data[done:])
        except OSError:
            try:  # an empty lock would block everyone for the stale window
                now = os.lstat(str(self.path))
                if made is not None and (now.st_ino, now.st_dev) == (made.st_ino, made.st_dev):
                    self.path.unlink()
            except OSError:
                pass
            raise
        finally:
            os.close(fd)
        return True

    def _sweep(self) -> None:
        """Remove claim, renamed and temporary files that a dead process left behind."""
        limit = max(self.stale_after_s, 60.0)
        shape = re.compile(r"^%s\.(?:[0-9a-f]{32}\.(?:stale|release)|[0-9a-f]{16}\.takeover"
                           r"|[A-Za-z0-9_]{8}\.tmp)$" % re.escape(self.path.name))
        try:
            names = list(self.path.parent.iterdir())
        except OSError:
            return
        for p in names:
            if not shape.match(p.name):
                continue
            try:
                if time.time() - os.lstat(str(p)).st_mtime > limit:
                    p.unlink()
            except OSError:
                pass

    def _drop_claim(self, claim: Path) -> None:
        """Remove this taker's claim after a takeover it did not complete, so the next
        taker of the same content is not held up until the sweep; a claim holding another
        token is left (and linked back if it was moved aside meanwhile)."""
        token = self._token
        if not token:
            return
        text, _ = self._read(claim)
        if text != token:
            return
        moved = self._side("release")
        try:
            os.rename(str(claim), str(moved))
        except OSError:
            return
        text, _ = self._read(moved)
        if text != token:
            try:
                os.link(str(moved), str(claim))
            except OSError:
                pass
        try:
            moved.unlink()
        except OSError:
            pass

    def _take_over(self, judged: Tuple[str, float]) -> bool:
        """Replace the lock judged stale (content and modification time); False if it
        changed meanwhile, including a refresh, or another process is taking it over."""
        judged_text, judged_mtime = judged
        self._sweep()
        digest = hashlib.sha1(judged_text.encode("utf-8")).hexdigest()[:16]
        claim = self.path.with_name("%s.%s.takeover" % (self.path.name, digest))
        try:
            fd = os.open(str(claim), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except OSError:
            return False
        try:
            os.write(fd, (self._token or "").encode("utf-8"))
        except OSError:
            return False
        finally:
            os.close(fd)
        moved = self._side("stale")
        mine, _ = self._read(claim)
        if mine != (self._token or ""):
            return False  # the claim was swept or replaced while this taker stalled
        try:
            os.rename(str(self.path), str(moved))
        except OSError:
            self._drop_claim(claim)
            return False
        text, mtime = self._read(moved)  # a rename keeps the modification time
        if text != judged_text or mtime != judged_mtime:
            self._put_back(moved)
            self._drop_claim(claim)
            return False
        try:
            moved.unlink()
        except OSError:
            pass
        return self._create()

    def acquire(self) -> bool:
        if self._token is not None:
            return self.held()
        self._token = uuid.uuid4().hex
        try:
            if self._create():
                return True
            self._sweep()
            judged = self._judge_stale()
            if judged is not None and self._take_over(judged):
                return True
        except OSError:
            pass
        self._token = None
        return False

    def _holds(self, token: Optional[str]) -> bool:
        if token is None:
            return False
        text, _ = self._read(self.path)
        if text is None or text == _IRREGULAR:
            return False
        record = _parse(text)
        return record is not None and record["token"] == token

    def held(self) -> bool:
        """True when the file at the path exists and holds this object's token."""
        return self._holds(self._token)

    def refresh(self) -> bool:
        """Mark the lock fresh; False when the lock is no longer this object's."""
        if not self.held():
            return False
        try:
            stamp = self.clock()
            os.utime(str(self.path), (stamp, stamp))
        except OSError:
            return False
        return self.held()

    def release(self) -> None:
        """Remove the lock file if this object still owns it."""
        token, self._token = self._token, None
        if token is None:
            return
        if not self._holds(token):
            # Taken over, or another process holds the file aside for a moment: never move
            # a lock that is not this object's.
            time.sleep(0.05)
            if not self._holds(token):
                return
        for attempt in (0, 1):
            moved = self._side("release")
            try:
                os.rename(str(self.path), str(moved))
            except OSError:
                # The path may be empty only because another process is putting a file
                # back; look once more after a short pause.
                if attempt == 0:
                    time.sleep(0.05)
                    if self._holds(token):
                        continue
                return
            text, _ = self._read(moved)
            record = None if text is None or text == _IRREGULAR else _parse(text)
            if record is not None and record["token"] == token:
                try:
                    moved.unlink()
                except OSError:
                    pass
            else:
                self._put_back(moved)
            return

    def __enter__(self) -> "Lock":
        if not self.acquire():
            raise LockBusy(self.path.name)
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()
