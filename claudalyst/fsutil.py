"""File helpers: atomic writes and a rename that never replaces."""

import ctypes
import errno
import os
import sys
import tempfile
from pathlib import Path
from typing import Optional

_AT_FDCWD = -100
_RENAME_NOREPLACE = 1  # renameat2, Linux
_RENAME_EXCL = 0x4  # renamex_np, macOS
_UNSUPPORTED = {errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP}


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write data so readers see the old or the new content, never a partial file."""
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def rename_noreplace(src: Path, dst: Path) -> Optional[bool]:
    """Rename src to dst in one step that fails when dst exists, with the system's own
    no-replace rename: True when renamed, False when dst exists, None when this system or
    filesystem offers no such rename, so the caller must fall back. Other OSErrors raise."""
    if os.name == "nt":
        try:
            os.rename(str(src), str(dst))  # never replaces on Windows
        except FileExistsError:
            return False
        return True
    call = _noreplace_call()
    if call is None:
        return None
    if call(os.fsencode(str(src)), os.fsencode(str(dst))) == 0:
        return True
    code = ctypes.get_errno()
    if code == errno.EEXIST:
        return False
    if code in _UNSUPPORTED:
        return None
    raise OSError(code, os.strerror(code), str(dst))


def _noreplace_call():
    """The C library's no-replace rename bound to (src, dst), or None where it has none."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return None
    if sys.platform.startswith("linux"):
        fn = getattr(libc, "renameat2", None)
        if fn is None:
            return None
        return lambda src, dst: fn(_AT_FDCWD, src, _AT_FDCWD, dst, _RENAME_NOREPLACE)
    if sys.platform == "darwin":
        fn = getattr(libc, "renamex_np", None)
        if fn is None:
            return None
        return lambda src, dst: fn(src, dst, _RENAME_EXCL)
    return None
