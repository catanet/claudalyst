"""Store location and layout."""

import ntpath
import os
import sys
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import List, Mapping, Optional, Tuple

from claudalyst.accounts import _normalize


def current_platform() -> str:
    """Return "linux", "wsl", "darwin" or "win32"."""
    if sys.platform.startswith("win"):
        return "win32"
    if sys.platform == "darwin":
        return "darwin"
    try:
        with open("/proc/version", encoding="utf-8", errors="replace") as handle:
            if "microsoft" in handle.read().lower():
                return "wsl"
    except OSError:
        pass
    return "linux"


_notes = []  # type: List[str]  # events seen before a store exists to log them in


def _account_home() -> Optional[str]:
    """The home folder the system records for this user, or None when there is none."""
    try:
        if os.name == "nt":
            found = os.path.expanduser("~")
            return None if found == "~" else found
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError, OSError):
        return None


def _qualified(value: str) -> bool:
    """False for a rooted path with no drive (`\\devhome`) where Windows paths are in use, since
    that names a different folder on each drive."""
    if os.name != "nt":
        return True
    return bool(ntpath.splitdrive(value)[0])


def home_from_env(env: Mapping[str, str]) -> Optional[Path]:
    """The home folder: `HOME` or `USERPROFILE` when absolute, else the one the system records
    for this user; None when no absolute one is known. A relative value is never resolved
    against the working folder, which would name a different store in every folder."""
    for key in ("HOME", "USERPROFILE"):
        value = env.get(key)
        if value and os.path.isabs(value) and _qualified(value):
            return Path(value)
    found = _account_home()
    return Path(found) if found and os.path.isabs(found) and _qualified(found) else None


def spellings(value: str) -> List[str]:
    """`value` and the forms other code names it by: made absolute and normalized (as the
    account resolver spells a folder under it), and with its links resolved both as given
    (as the kernel resolves a `..` after a link) and once normalized."""
    forms = [value]
    try:
        normal = _normalize(value)
        forms += [normal, os.path.realpath(value), os.path.realpath(normal)]
    except (OSError, ValueError):
        pass
    return list(dict.fromkeys(forms))


@lru_cache(maxsize=64)
def home_forms(value: str) -> Tuple[str, ...]:
    """Every spelling a folder under the home `value` can carry (`spellings`), or just
    `value` when it is not an absolute path of this system. Cached: scrubbing asks per text."""
    if os.path.isabs(value) and _qualified(value):
        return tuple(spellings(value))
    return (value,)


def known_homes(env: Mapping[str, str]) -> List[str]:
    """Every home folder this process can know: the `home_from_env` one, each absolute
    qualified `HOME` and `USERPROFILE`, and the one the system records for this user, each
    spelled as given, normalized and with links resolved (`spellings`). A path under any of
    them names this user, so the log scrubs them all."""
    found = home_from_env(env)
    candidates = [str(found) if found is not None else None,
                  env.get("HOME"), env.get("USERPROFILE"), _account_home()]
    homes = []  # type: List[str]
    for value in candidates:
        if value and os.path.isabs(value) and _qualified(value):
            homes.extend(form for form in spellings(value) if form not in homes)
    return homes


def store_root(env: Mapping[str, str], platform: str, home: Path) -> Path:
    """The store folder, always absolute. A relative `CLAUDALYST_HOME`, `XDG_DATA_HOME` or
    `LOCALAPPDATA` is ignored (it would name a different folder in every working directory);
    a relative `CLAUDALYST_HOME` is noted for `ensure_dirs` to log."""
    override = env.get("CLAUDALYST_HOME")
    if override:
        if os.path.isabs(override):
            return Path(override)
        if "home-relative" not in _notes:
            _notes.append("home-relative")
    if platform == "win32":
        base = env.get("LOCALAPPDATA")
        local = Path(base) if base and os.path.isabs(base) else home / "AppData" / "Local"
        return local / "claudalyst"
    if platform == "darwin":
        return home / "Library" / "Application Support" / "claudalyst"
    xdg = env.get("XDG_DATA_HOME")
    if xdg and os.path.isabs(xdg):
        return Path(xdg) / "claudalyst"
    return home / ".local" / "share" / "claudalyst"


MARKER_NAME = ".claudalyst-store"
PURGING_NAME = ".claudalyst-purging"
PURGE_STALE_S = 600.0  # a purging marker older than this is a purge that died
MARKER_TEXT = "claudalyst store\n"


@dataclass(frozen=True)
class StorePaths:
    root: Path
    db: Path
    skills: Path
    archive: Path
    config: Path
    logs: Path
    worker_cwd: Path
    jobs_pending: Path
    jobs_running: Path
    jobs_bad: Path
    locks: Path
    marker: Path
    purging: Path


def store_paths(root: Path) -> StorePaths:
    root = Path(root)
    return StorePaths(
        root=root,
        db=root / "state.db",
        skills=root / "skills",
        archive=root / "archive",
        config=root / "config.json",
        logs=root / "logs",
        worker_cwd=root / "worker-cwd",
        jobs_pending=root / "jobs" / "pending",
        jobs_running=root / "jobs" / "running",
        jobs_bad=root / "jobs" / "bad",
        locks=root / "locks",
        marker=root / MARKER_NAME,
        purging=root / PURGING_NAME,
    )


def purge_in_progress(p: StorePaths, now: Optional[float] = None) -> bool:
    """True while `purge` has the store marked for removal: a hook or a command that sees it
    does nothing, so it cannot recreate what the purge removes. A marker older than
    `PURGE_STALE_S` is ignored."""
    try:
        age = (time.time() if now is None else now) - os.lstat(str(p.purging)).st_mtime
    except OSError:
        return False
    return age <= PURGE_STALE_S


def _log(p: StorePaths, event: str, **fields: str) -> None:
    """Log into the store unless its `logs` folder is a link."""
    if os.path.islink(str(p.logs)):
        return
    from claudalyst.log import log  # imported here: log imports this module
    log(p, event, **fields)


def _is_fresh(root: Path) -> bool:
    """True when the root does not exist yet or is an empty folder."""
    try:
        return not any(root.iterdir())
    except FileNotFoundError:
        return True
    except OSError:
        return False


def ensure_dirs(p: StorePaths) -> None:
    """Create the store folders; the store is private to its OS user (0700).

    The marker that identifies a store is written only into a root this call creates or that
    exists and is empty, never into a folder that already holds other entries. A subfolder
    that is a link is skipped: nothing is created inside it.
    """
    fresh = _is_fresh(p.root)
    p.root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name != "nt":
        try:
            if p.root.stat().st_mode & 0o077:
                p.root.chmod(0o700)
        except OSError:
            pass
    if fresh:
        _write_marker(p.marker)
    linked = []  # type: List[str]
    for top, below in ((p.skills, ()), (p.archive, ()), (p.logs, ()), (p.worker_cwd, ()),
                       (p.jobs_pending.parent, (p.jobs_pending, p.jobs_running, p.jobs_bad)),
                       (p.locks, ())):
        if os.path.islink(str(top)):
            linked.append(top.name)
            continue
        top.mkdir(parents=True, exist_ok=True, mode=0o700)
        for folder in below:
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in linked:
        _log(p, "store-link", folder=name)
    while _notes:
        _log(p, _notes.pop())


def _write_marker(marker: Path) -> None:
    """Create the file that marks the folder as a store; an existing path is left alone."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(marker), flags, 0o600)
    except OSError:
        return  # present already, or not writable: the store works without it
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(MARKER_TEXT)
