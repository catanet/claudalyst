"""Repository identity: the same id from a subfolder, a work tree or another clone."""

import hashlib
import os
import re
import sys
from dataclasses import dataclass
from typing import Callable, Optional

from claudalyst.git import run_git


@dataclass(frozen=True)
class Repo:
    """A repository. `root` and `common_dir` are the real paths (a name that is not valid
    UTF-8 keeps its escaped bytes) and are the ones to open. Text written to a database
    or a file goes through `storable`, which is lossy and never read back as a path.
    `git_top` is false when git gave no top folder (`root` is then the folder asked from)."""

    id: str
    kind: str  # "remote" | "root-commit" | "path"
    identity: str
    root: str
    common_dir: Optional[str]
    git_top: bool = True

    @property
    def stored_identity(self) -> str:
        return storable(self.identity)

    @property
    def stored_root(self) -> str:
        return storable(self.root)

    @property
    def stored_common_dir(self) -> Optional[str]:
        return None if self.common_dir is None else storable(self.common_dir)


_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?"
_HOSTNAME = r"(?:\[[0-9A-Fa-f:.]+\]|%s(?:\.%s)*)" % (_LABEL, _LABEL)
_HOST = re.compile(_HOSTNAME)
_HOST_PORT = re.compile("(%s)(?::[0-9]+)?" % _HOSTNAME)


def normalize_remote(url: str) -> str:
    """host/path with scheme, user information, port, query and a trailing .git removed.

    The host is lowercased. A local path, a file URL, a malformed authority or an
    empty value has no remote identity and gives "".
    """
    stripped = url.strip()
    if any(ord(c) < 0x20 or c in "\x7f\u2028\u2029" for c in stripped):
        return ""
    text = re.split(r"[?#]", stripped, maxsplit=1)[0]
    if not text or text.startswith(("/", ".", "~")) or re.match(r"^[A-Za-z]:[\\/]", text):
        return ""
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.\-]*)://(.*)$", text)
    if m:
        if m.group(1).lower() == "file":
            return ""
        authority, _, path = m.group(2).partition("/")
        m_host = _HOST_PORT.fullmatch(authority.rsplit("@", 1)[-1])
        if not m_host:
            return ""
        host = m_host.group(1)
    else:
        # scp-like form: [user@]host:path, where the host may be a bracketed address
        bracketed = re.match(r"^(?:[^:/\[\]]*@)?(\[[^\]]*\]):(.*)$", text)
        if bracketed:
            host, path = bracketed.group(1), bracketed.group(2)
        else:
            left, sep, path = text.partition(":")
            if not sep:
                return ""
            host = left.rsplit("@", 1)[-1]
        if path.startswith((":", "//")) or not _HOST.fullmatch(host):
            return ""
    host = host.lower()
    path = path.strip("/")
    if path.lower().endswith(".git"):
        path = path[:-4]
    return host + "/" + path if path else host


def repo_id_for(identity: str) -> str:
    return hashlib.sha256(identity.encode("utf-8", errors="surrogateescape")).hexdigest()[:16]


def storable(value: str) -> str:
    """value if it encodes as UTF-8, else a copy with undecodable bytes replaced."""
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _folds_case(path: str) -> bool:
    """True when the file system holding `path` treats names that differ only in case as
    one: the same folder is reached by the real name with its letter case swapped. The swapped
    name is not followed, so a link of that name to the folder does not count. A name without
    letters cannot tell, and the platform's usual behavior is assumed."""
    real = os.path.realpath(path)
    swapped = os.path.basename(real).swapcase()
    if swapped == os.path.basename(real):
        return os.name == "nt" or sys.platform == "darwin"
    try:
        return os.path.samestat(os.stat(real),
                                os.lstat(os.path.join(os.path.dirname(real), swapped)))
    except OSError:
        return False


def _path_identity(path: str) -> str:
    """The real path, case-folded only where the file system folds case."""
    real = os.path.realpath(path)
    return real.casefold() if _folds_case(real) else real


def _repo(identity: str, kind: str, root: str, common_dir: Optional[str],
          git_top: bool = True) -> Repo:
    return Repo(repo_id_for(identity), kind, identity, root, common_dir, git_top)


def inside(root: str, folder: str) -> bool:
    """True when `folder` is `root` or lies below it, both with links resolved. A repository's
    own configuration (`core.worktree`) can name a top folder that does not hold the folder
    git was asked from; such a root is not the folder's to write into."""
    real_root = os.path.normcase(os.path.realpath(root))
    real = os.path.normcase(os.path.realpath(folder))
    try:
        return os.path.commonpath([real_root, real]) == real_root
    except ValueError:  # different drives, or one path relative
        return False


def resolve_repo(cwd: str, git: Callable[..., Optional[str]] = run_git,
                 timeout: float = 5.0) -> Repo:
    """The repository cwd belongs to; a plain-path identity when git gives no answer."""
    top = git(cwd, "rev-parse", "--show-toplevel", timeout=timeout)
    if not top:
        identity = _path_identity(cwd)
        return _repo(identity, "path", os.path.realpath(cwd), None, git_top=False)
    root = os.path.realpath(top)
    common = git(cwd, "rev-parse", "--git-common-dir", timeout=timeout)
    common_dir = os.path.realpath(os.path.join(cwd, common)) if common else None

    remote = git(cwd, "remote", "get-url", "origin", timeout=timeout)
    identity = normalize_remote(remote) if remote else ""
    if identity:
        return _repo(identity, "remote", root, common_dir)

    roots = git(cwd, "rev-list", "--max-parents=0", "HEAD", timeout=timeout)
    if roots:
        identity = sorted(roots.split())[0]
        return _repo(identity, "root-commit", root, common_dir)

    identity = _path_identity(root)
    return _repo(identity, "path", root, common_dir)
