"""Lock files created with O_CREAT | O_EXCL, taken over when stale or abandoned."""

import errno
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
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_OS_LOCK_TRIES = 20  # tries 5 ms apart at the OS lock, which a probe holds only for a moment
# The errors by which a filesystem says it has no `flock`; any other failure is not trusted.
_UNSUPPORTED = frozenset(getattr(errno, name) for name in ("EOPNOTSUPP", "ENOTSUP")
                         if hasattr(errno, name))
# Why a lock file cannot be opened when no holder could hold an OS lock on it: it is missing,
# a link or a socket.
_NOT_HELD = frozenset((errno.ENOENT, errno.ELOOP, errno.ENXIO))
# A file this user cannot open: a holder that opened it before its mode changed may still hold
# its OS lock, so for a lock whose holders keep one (os_held) this tells nothing.
_DENIED = frozenset((errno.EACCES, errno.EPERM))
# Why file locking kept a lock from being taken (`Lock.problem`), as reason codes.
OS_LOCK_FAILED = "os-lock-failed"  # the system refused an OS lock, or a probe of one failed
LOCK_DENIED = "lock-denied"  # an os_held lock file this user cannot open was kept as held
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

    With os_held, the holder also keeps an OS lock on its file (POSIX `flock`), which the
    system lets go when the process ends: while a process holds it, the lock is never stale,
    however long since its last refresh, so a live holder that could not refresh it (a machine
    asleep past stale_after_s) keeps it until it lets go, and one that died is taken over as
    before. Where OS locks are missing or unsupported (no `fcntl` module, or `_UNSUPPORTED`),
    the age rules alone apply; any other failure to take the OS lock refuses the acquisition
    (`problem` tells it), and so does a hold whose file cannot be shown to be the one it made.
    The OS lock is taken through a writable descriptor, as some network filesystems require for
    an exclusive one. Any lock is judged live while its file carries such a hold, and while
    that cannot be told (a probe that fails for another reason, or for os_held a file this user
    can no longer open) unless its process is positively gone. A takeover of an os_held lock
    holds an exclusive OS lock on the stale file through its rename and check, so a holder that
    takes its OS lock after the probe is never moved aside; one it cannot take refuses the
    takeover. A lock is never made or taken over in a folder that is a symbolic link, which
    could point at another store's locks.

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
                 notify: Optional[Callable[[str], None]] = None,
                 os_held: bool = False) -> None:
        self.path = Path(path)
        self.stale_after_s = stale_after_s
        self.clock = clock
        self.os_held = os_held
        self._notify = notify  # called once if the lock path is a folder
        self._notified = False
        self._token = None  # type: Optional[str]
        self._fd = None  # type: Optional[int]  # the OS lock this holder keeps (os_held)
        # Why the last acquisition was refused by file locking, when it was: `OS_LOCK_FAILED`
        # when the system refused an OS lock, or a probe could not tell whether one is held, for
        # a reason other than locking being unsupported (`_UNSUPPORTED`), as on a filesystem
        # whose `flock` fails; `LOCK_DENIED` when a lock file this user cannot open was kept as
        # held (os_held). None otherwise.
        self.problem = None  # type: Optional[str]

    @property
    def os_refused(self) -> bool:
        """True when the last acquisition was refused because OS locks fail here (`problem`)."""
        return self.problem == OS_LOCK_FAILED

    def _folder_ok(self) -> bool:
        """True when the lock's folder is a folder of its own, not a symbolic link."""
        try:
            return stat.S_ISDIR(os.lstat(str(self.path.parent)).st_mode)
        except OSError:
            return False

    def _hold_os(self) -> bool:
        """With os_held, take the OS lock on the file just made, through a writable descriptor;
        True when it is taken on the file at the path that holds this object's token, or when
        this platform or file system has none (`_UNSUPPORTED`), so the lock holds by its age
        alone. False when it could not be taken for any other reason (the file could not be
        opened, `flock` failed or stayed busy), or the file it holds cannot be shown to be this
        holder's (a read that fails, another file at the path), which leaves the caller without
        a protected hold."""
        if not self.os_held:
            return True
        try:
            import fcntl
        except ImportError:
            return True
        try:
            fd = os.open(str(self.path), os.O_RDWR | _NOFOLLOW | _NONBLOCK)
        except OSError:
            return False
        taken = False
        for _ in range(_OS_LOCK_TRIES):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                time.sleep(0.005)
                continue
            except OSError as exc:
                taken = exc.errno in _UNSUPPORTED  # no OS locks on this file system
                self.problem = None if taken else OS_LOCK_FAILED
                break
            if self._same(fd, self.path) and self.held():
                self._fd = fd
                return True
            break  # ownership not shown: never a hold by guess
        os.close(fd)
        return taken

    @staticmethod
    def _same(fd: Optional[int], path: Path) -> bool:
        """True when the open file `fd` is the file at `path` (no descriptor: nothing to
        compare); False when they differ or cannot be compared."""
        if fd is None:
            return True
        try:
            held, there = os.fstat(fd), os.lstat(str(path))
        except OSError:
            return False
        return (held.st_ino, held.st_dev) == (there.st_ino, there.st_dev)

    def _seize(self) -> Tuple[bool, Optional[int]]:
        """With os_held, before a takeover renames the file judged stale: an exclusive OS lock
        on it, through a writable descriptor, kept until the takeover has checked what it moved,
        so a holder that takes its OS lock after the probe (`_os_live`) is never moved aside.
        (True, fd) when taken; (True, None) when no holder can hold one (no `fcntl` module,
        `_UNSUPPORTED`, or no file a holder could have opened: `_NOT_HELD`); (False, None) when
        a process holds it or that cannot be told (`problem` names a file this user cannot open
        or a failing `flock`)."""
        if not self.os_held:
            return True, None
        try:
            import fcntl
        except ImportError:
            return True, None
        try:
            fd = os.open(str(self.path), os.O_RDWR | _NOFOLLOW | _NONBLOCK)
        except OSError as exc:
            if exc.errno in _DENIED:
                self.problem = LOCK_DENIED
            return exc.errno in _NOT_HELD, None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False, None
        except OSError as exc:
            os.close(fd)
            if exc.errno in _UNSUPPORTED:
                return True, None
            self.problem = OS_LOCK_FAILED
            return False, None
        return True, fd

    def _keep_os(self) -> bool:
        """After the lock file is made: True when the OS lock is taken as well (`_hold_os`);
        otherwise the file is released and False."""
        if self._hold_os():
            return True
        self.release()
        return False

    def _drop_os(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                os.close(fd)  # which also lets go of the OS lock
            except OSError:
                pass

    def _os_live(self) -> Optional[bool]:
        """True when a process holds an OS lock on the lock file (`_hold_os`), so its holder
        is alive whatever the file's age; False when none does or can: no file, or none a
        holder could have opened (`_NOT_HELD`: a holder opens the regular file it made), or no
        OS locks here (`_UNSUPPORTED`). A file this user cannot open (`_DENIED`) is such a file
        only for a lock whose holders keep no OS lock. None when it cannot be told: the file
        cannot be opened or `flock` fails for another reason; `problem` then names a file this
        user cannot open (`LOCK_DENIED`) or a failing `flock` (`OS_LOCK_FAILED`)."""
        try:
            import fcntl
        except ImportError:
            return False
        try:
            fd = os.open(str(self.path), os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
        except OSError as exc:
            if exc.errno in _NOT_HELD or (exc.errno in _DENIED and not self.os_held):
                return False
            if exc.errno in _DENIED:
                self.problem = LOCK_DENIED
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError as exc:
            if exc.errno in _UNSUPPORTED:
                return False
            self.problem = OS_LOCK_FAILED
            return None
        finally:
            os.close(fd)  # which also lets go of the shared lock just taken
        return False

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
        it is live or unreadable. A folder at the path is never judged stale, nor a file a
        live process holds an OS lock on (`_os_live`), whatever its age. When that hold cannot
        be told, only a file whose recorded process is positively gone on this host is stale; one
        kept for that leaves the probe's `problem` in place."""
        judged = self._judge_by_record()
        if judged is None:
            return None
        live = self._os_live()
        if live is None:
            if not self._owner_gone(judged[0]):
                return None
            self.problem = None  # what the probe could not tell no longer matters
        return None if live else judged

    @staticmethod
    def _owner_gone(text: str) -> bool:
        """True when the lock content names a process on this host that is gone."""
        record = None if text == _IRREGULAR else _parse(text)
        return (record is not None and record["host"] in (None, socket.gethostname())
                and not pid_alive(record["pid"]))

    def _note_denied(self) -> None:
        """With os_held, name a lock file this user cannot open (`LOCK_DENIED`) in `problem`,
        however recent: its holder may still hold its OS lock, so it is kept as held."""
        if not self.os_held:
            return
        try:
            os.close(os.open(str(self.path), os.O_RDONLY | _NOFOLLOW | _NONBLOCK))
        except OSError as exc:
            if exc.errno in _DENIED:
                self.problem = LOCK_DENIED

    def _judge_by_record(self) -> Optional[Tuple[str, float]]:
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
            if text == _IRREGULAR and not by_mtime and stat.S_ISREG(info.st_mode):
                self._note_denied()  # a recent file is kept as held: say why it cannot be read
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
        free, fd = self._seize()
        if not free:
            self._drop_claim(claim)
            return False
        try:
            try:
                os.rename(str(self.path), str(moved))
            except OSError:
                self._drop_claim(claim)
                return False
            text, mtime = self._read(moved)  # a rename keeps the modification time
            if text != judged_text or mtime != judged_mtime or not self._same(fd, moved):
                self._put_back(moved)
                self._drop_claim(claim)
                return False
            try:
                moved.unlink()
            except OSError:
                pass
        finally:
            if fd is not None:
                os.close(fd)  # the moved file is gone: a holder that takes it now holds nothing
        return self._create()

    def acquire(self) -> bool:
        if self._token is not None:
            return self.held()
        self.problem = None
        if not self._folder_ok():
            return False
        self._token = uuid.uuid4().hex
        try:
            if self._create():
                return self._keep_os()
            self._sweep()
            judged = self._judge_stale()
            if judged is not None and self._take_over(judged):
                return self._keep_os()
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

    def lost(self) -> bool:
        """True only when the lock is positively no longer this object's: its file is gone or
        names another holder. A file that cannot be read now is not taken for lost."""
        if self._token is None:
            return True
        try:
            os.lstat(str(self.path))
        except FileNotFoundError:
            return True
        except OSError:
            return False
        text, _ = self._read(self.path)
        if text is None or text == _IRREGULAR:
            return False
        record = _parse(text)
        return record is not None and record["token"] != self._token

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

    def release(self) -> bool:
        """Remove the lock file if this object still owns it, then let go of its OS lock. True
        unless the file at the path still holds this object's token (the rename that removes
        it failed): the object then keeps the token, so it still holds the lock by its file and
        can release it again."""
        token = self._token
        try:
            self._release()
        finally:
            self._drop_os()
        if token is not None and self._holds(token):
            self._token = token
            return False
        return True

    def _release(self) -> None:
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
