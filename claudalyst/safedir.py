"""Link-safe access to a folder tree that may be controlled by someone else.

`Dir` is an open folder. On POSIX every step (open a child, `stat`, `mkdir`, `rename`,
`replace`, `unlink`, `rmdir`, `listdir`) is relative to its descriptor with `dir_fd=` and
`O_NOFOLLOW`, so a folder swapped for a link after it was checked cannot redirect the step.
Every step on a closed descriptor-based `Dir` raises ValueError. Without descriptor support the same steps run on paths with `lstat` checks; directory
junctions on Windows are checked in the Windows phase.

Reads return None only for true absence, a link, or something that is not a regular file;
any other `OSError` (for example `EIO` or `EACCES`) propagates, so a transient failure is
never mistaken for "not there" or "changed".

Residual windows. No step passes through a link, but a few steps check and then act in two
system calls, and file operations without OS-level locks cannot make that pair atomic:
- `unlink_if` hashes a file and then unlinks it by name, so a file moved into that name in
  between is unlinked unchecked;
- `sync`'s update of an owned folder verifies a file's old hash and later replaces it by
  name, so a change made in between is overwritten;
- `Dir.root` opens the root by path (the real path git reported a moment earlier, inside
  the user's own folders), so an ancestor renamed in between redirects it;
- an open `Dir` follows its folder when the folder is moved, so later steps land in the
  folder this code opened, wherever it now sits.
Each window needs another process running as the user to move entries between the two calls.
Such a process can already write anywhere the user can; static repository content (a clone,
a checkout, an archive) cannot win the race.
"""

import errno
import hashlib
import os
import stat
import uuid
from contextlib import ExitStack
from typing import AbstractSet, Dict, Generator, List, Optional, Tuple

SKILL_FILE = "SKILL.md"
MAX_READ = 1 << 20
NOT_EMPTY = (errno.ENOTEMPTY, errno.EEXIST)

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_VANISHED = (errno.ENOENT, errno.ELOOP, errno.ENOTDIR, errno.ENXIO)

USE_FD = (
    os.name != "nt" and _NOFOLLOW != 0 and _DIRECTORY != 0
    and os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
    and os.stat in os.supports_follow_symlinks and os.mkdir in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd and os.rmdir in os.supports_dir_fd
    and os.rename in os.supports_dir_fd and os.listdir in os.supports_fd)


class Unsafe(Exception):
    """A path is a link or not the plain folder or file it must be."""

    def __init__(self, message: str, where: str = "") -> None:
        super().__init__(message)
        self.where = where


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Dir:
    """An open folder. With descriptors each step is relative to it; otherwise paths and lstat."""

    def __init__(self, fd: Optional[int], path: str) -> None:
        self.fd = fd
        self.path = path
        self._by_fd = fd is not None

    @classmethod
    def root(cls, path: str) -> "Dir":
        """Open a folder named by the caller (the repository root, a git folder)."""
        if USE_FD:
            return cls(os.open(path, os.O_RDONLY | _DIRECTORY), path)
        if not stat.S_ISDIR(os.stat(path).st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "not a folder", path)
        return cls(None, path)

    def __enter__(self) -> "Dir":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._by_fd and self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _dfd(self) -> int:
        """The folder's descriptor. ValueError once closed: `dir_fd=None` would act on the
        process's working folder instead."""
        if self.fd is None:
            raise ValueError("closed")
        return self.fd

    def _join(self, name: str) -> str:
        return os.path.join(self.path, name)

    def _open(self, name: str, flags: int, mode: int = 0o666) -> int:
        if self._by_fd:
            return os.open(name, flags, mode, dir_fd=self._dfd())
        return os.open(self._join(name), flags, mode)

    def stat(self, name: str) -> Optional[os.stat_result]:
        try:
            if self._by_fd:
                return os.stat(name, dir_fd=self._dfd(), follow_symlinks=False)
            return os.lstat(self._join(name))
        except FileNotFoundError:
            return None

    def identity(self) -> Tuple[int, int]:
        """The open folder's own (`st_dev`, `st_ino`)."""
        st = os.fstat(self._dfd()) if self._by_fd else os.lstat(self.path)
        return st.st_dev, st.st_ino

    def child(self, name: str) -> Optional["Dir"]:
        """The folder `name`, None when absent; Unsafe when it is a link or not a folder."""
        if self._by_fd:
            try:
                fd = self._open(name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW)
            except FileNotFoundError:
                return None
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise Unsafe("%s is a link or not a folder" % name, name)
                raise
            return Dir(fd, self._join(name))
        st = self.stat(name)
        if st is None:
            return None
        if not stat.S_ISDIR(st.st_mode):
            raise Unsafe("%s is a link or not a folder" % name, name)
        return Dir(None, self._join(name))

    def listdir(self) -> List[str]:
        return os.listdir(self._dfd() if self._by_fd else self.path)

    def names(self) -> Generator[str, None, None]:
        """The folder's entry names, read one at a time (a caller may stop early)."""
        with os.scandir(self._dfd() if self._by_fd else self.path) as entries:
            for entry in entries:
                yield entry.name

    def mkdir(self, name: str) -> None:
        if self._by_fd:
            os.mkdir(name, 0o777, dir_fd=self._dfd())
        else:
            os.mkdir(self._join(name), 0o777)

    def unlink(self, name: str) -> None:
        if self._by_fd:
            os.unlink(name, dir_fd=self._dfd())
        else:
            os.unlink(self._join(name))

    def rmdir(self, name: str) -> None:
        if self._by_fd:
            os.rmdir(name, dir_fd=self._dfd())
        else:
            os.rmdir(self._join(name))

    def rename(self, name: str, target: "Dir", new_name: str) -> None:
        if self._by_fd:
            os.rename(name, new_name, src_dir_fd=self._dfd(), dst_dir_fd=target._dfd())
        else:
            os.rename(self._join(name), target._join(new_name))

    def _open_regular(self, name: str) -> Optional[int]:
        """A read descriptor for a regular file; None when absent, a link, not a plain file,
        or a file with more than one hard link (its content may belong to any other path)."""
        st = self.stat(name)
        if st is None or not stat.S_ISREG(st.st_mode):
            return None
        try:
            fd = self._open(name, os.O_RDONLY | _NOFOLLOW | _NONBLOCK)
        except OSError as exc:
            if exc.errno in _VANISHED:
                return None
            raise
        try:
            opened = os.fstat(fd)
            plain = stat.S_ISREG(opened.st_mode) and opened.st_nlink <= 1
        except BaseException:
            os.close(fd)
            raise
        if not plain:
            os.close(fd)
            return None
        return fd

    def read(self, name: str, cap: Optional[int] = None,
             truncate: bool = False) -> Optional[bytes]:
        """The content of a regular file of at most `cap` bytes (MAX_READ by default); None
        when absent, not a plain file, or larger (unless `truncate`, which returns the first
        `cap` bytes). Other errors propagate."""
        limit = MAX_READ if cap is None else cap
        fd = self._open_regular(name)
        if fd is None:
            return None
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(limit + 1)
        if len(data) <= limit:
            return data
        return data[:limit] if truncate else None

    def digest(self, name: str) -> Optional[str]:
        """The sha256 of a regular file's content; None when absent, not a plain file, or
        larger than MAX_READ (no file Claudalyst writes is that large)."""
        fd = self._open_regular(name)
        if fd is None:
            return None
        try:
            too_large = os.fstat(fd).st_size > MAX_READ
        except BaseException:
            os.close(fd)
            raise
        if too_large:
            os.close(fd)
            return None
        hasher = hashlib.sha256()
        with os.fdopen(fd, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 16), b""):
                hasher.update(chunk)
        return hasher.hexdigest()

    def _require_plain(self, name: str) -> None:
        st = self.stat(name)
        if st is not None and not stat.S_ISREG(st.st_mode):
            raise Unsafe("%s is not a plain file" % name, name)

    def write(self, name: str, data: bytes, tmp: Optional[str] = None) -> None:
        """Write `name` atomically through a temporary file (named `tmp` when given).

        Unsafe when `name` exists and is not a plain file.
        """
        self._require_plain(name)
        tmp = tmp or ".%s.%s.tmp" % (name, uuid.uuid4().hex)
        fd = self._open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            if self._by_fd:
                os.replace(tmp, name, src_dir_fd=self._dfd(), dst_dir_fd=self._dfd())
            else:
                os.replace(self._join(tmp), self._join(name))
        except BaseException:
            try:
                self.unlink(tmp)
            except OSError:
                pass
            raise

    def append(self, name: str, data: bytes) -> None:
        """Append to a regular file, creating it; never blocks on a FIFO or follows a link.

        Unsafe, with nothing appended, when the file has more than one link: a hard link could
        name a file outside this folder.
        """
        self._require_plain(name)
        fd = self._open(name, os.O_WRONLY | os.O_APPEND | os.O_CREAT | _NOFOLLOW | _NONBLOCK)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise Unsafe("%s is not a plain file" % name, name)
            if st.st_nlink > 1:
                raise Unsafe("%s has more than one link" % name, name)
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(data)
        finally:
            if fd >= 0:
                os.close(fd)


def split(rel: str) -> Tuple[List[str], str]:
    parts = rel.split("/")
    return parts[:-1], parts[-1]


def walk(base: Dir, parts: List[str], stack: ExitStack, create: bool) -> Optional[Dir]:
    """The folder base/parts, opened link-safe; None when absent and not `create`."""
    current = base
    for part in parts:
        nxt = current.child(part)
        if nxt is None:
            if not create:
                return None
            current.mkdir(part)
            nxt = current.child(part)
            if nxt is None:
                raise Unsafe("%s vanished" % part, part)
        stack.enter_context(nxt)
        current = nxt
    return current


def walk_create(base: Dir, parts: List[str], stack: ExitStack) -> Dir:
    folder = walk(base, parts, stack, True)
    if folder is None:
        raise Unsafe("folder vanished", "/".join(parts))
    return folder


def digest_rel(folder: Dir, rel: str) -> Optional[str]:
    parts, leaf = split(rel)
    with ExitStack() as stack:
        try:
            parent = walk(folder, parts, stack, False)
        except Unsafe:
            return None
        return None if parent is None else parent.digest(leaf)


def unlink_if(folder: Dir, rel: str, expected: str) -> bool:
    """Unlink folder/rel when it is a plain file whose content hash is `expected`.

    True when the file is gone or was never there; False when it was left because it changed,
    is not a plain file, or sits behind a link. A failing unlink or read raises OSError.
    """
    parts, leaf = split(rel)
    with ExitStack() as stack:
        try:
            parent = walk(folder, parts, stack, False)
        except Unsafe:
            return False
        if parent is None or parent.stat(leaf) is None:
            return True
        if parent.digest(leaf) != expected:
            return False
        parent.unlink(leaf)
        return True


def prune_dirs(folder: Dir, rels: List[str], only: Optional[AbstractSet[str]] = None) -> None:
    """rmdir the subfolders that held the given files, deepest first; a non-empty one stays,
    and so does one not in `only` (the folders the caller made) when it is given."""
    dirs = set()  # type: set
    for rel in rels:
        parts, _ = split(rel)
        for depth in range(1, len(parts) + 1):
            dirs.add("/".join(parts[:depth]))
    if only is not None:
        dirs &= set(only)
    for rel_dir in sorted(dirs, key=lambda d: -d.count("/")):
        parts, leaf = split(rel_dir)
        with ExitStack() as stack:
            try:
                parent = walk(folder, parts, stack, False)
            except Unsafe:
                continue
            st = None if parent is None else parent.stat(leaf)
            if parent is None or st is None or not stat.S_ISDIR(st.st_mode):
                continue
            try:
                parent.rmdir(leaf)
            except OSError as exc:
                if exc.errno not in NOT_EMPTY:
                    raise


def remove_recorded(folder: Dir, files: Dict[str, str],
                    only: Optional[AbstractSet[str]] = None) -> List[str]:
    """Delete the recorded files whose content still matches (SKILL.md last), prune emptied
    subfolders (only those in `only`, when given), and return the names left in place
    because they changed."""
    names = sorted((r for r in files if r != SKILL_FILE), key=lambda r: -r.count("/"))
    if SKILL_FILE in files:
        names.append(SKILL_FILE)
    kept = [rel for rel in names if not unlink_if(folder, rel, files[rel])]
    prune_dirs(folder, list(files), only)
    return kept
