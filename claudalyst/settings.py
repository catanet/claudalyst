"""The settings the person chooses: showing them, changing one, and the first-run walk-through.

The settings live in `config.json` (`config.CHOICES`); changing one rewrites the whole file
atomically and keeps every other key. The same write sets `initialized` in that file, so a
setting is never in effect while the session-start notice still asks for it. Output is fixed text: a setting's name, its value and
the allowed values, never stored text.
"""

import json
import sqlite3
import time
from dataclasses import fields
from functools import partial
from pathlib import Path
from typing import Callable, Dict, List, Mapping, Optional, TextIO

from .config import CHOICES, INITIALIZED, MEANINGS, Config, Limits, _overrides, valid_prefix
from .fsutil import atomic_write_text
from .locks import Lock
from .paths import store_paths

LOCK_NAME = "config.lock"
LOCK_STALE_S = 30.0  # a write takes milliseconds; a lock this old was left by a dead process
LOCK_WAIT_S = 2.0  # how long a change waits for another change to finish
LOCK_STEP_S = 0.05
PROMPT_TRIES = 3  # answers asked for one setting before its current value is kept
CHANGE_HINT = ("To choose one, run `config set KEY VALUE` through the learn skill "
               "(/claudalyst:learn) or `hooks/launch.sh`.")


def describe(key: str, cfg: Config) -> str:
    """One line: the setting, its value and its allowed values (the default first)."""
    return "%s = %s  (%s)" % (key, getattr(cfg, key), " | ".join(CHOICES[key]))


def show(cfg: Config) -> List[str]:
    """Each setting with its value and a one-line meaning."""
    lines = []  # type: List[str]
    for key in CHOICES:
        lines.append(describe(key, cfg))
        lines.append("    " + MEANINGS[key])
    return lines


def _read(path: Path) -> Optional[Dict[str, object]]:
    """The JSON object in `path` ({} when there is no file), or None when it is unreadable."""
    try:
        with open(str(path), encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):  # RecursionError: nested past the parser
        return None
    return data if isinstance(data, dict) else None


def initialized(path: Path) -> bool:
    """True once the settings were offered: `config set` or `init` wrote the file at `path`.

    An older store recorded the flag in its database's `meta` instead; one found there counts,
    and is carried into the file (`write`) when that can be done at once, so an upgrade does not
    ask for the settings again. An unreadable file is never written: the flag is only read. The carry never waits for the lock and never raises (the session
    start reads this): a busy lock or a failed write leaves it to a later call."""
    data = _read(path)
    if data is None:
        return _marked_in_database(path)  # nothing is carried into a file that is unreadable
    if data.get(INITIALIZED) is True:
        return True
    if not _marked_in_database(path):
        return False
    try:
        write(path, {}, store_paths(path.parent).locks / LOCK_NAME, wait_s=0.0)
    except OSError:
        pass
    return True


def _marked_in_database(path: Path) -> bool:
    """True when the store's database, next to the settings file, holds the older `meta`
    flag; it is opened read-only, and never created."""
    db_path = store_paths(path.parent).db
    if not db_path.is_file():
        return False
    try:
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True,
                               timeout=LOCK_STEP_S)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (INITIALIZED,)).fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError, ValueError):
        return False
    return row is not None and row[0] not in (None, "", "0")


def _parse_value(key: str, raw: str) -> object:
    nested = key.startswith("limits.")
    name = key[7:] if nested else key
    cls = Limits if nested else Config
    default = getattr(cls(), name)
    value: object = raw
    if isinstance(default, bool):
        if raw.lower() not in ("true", "false"):
            raise ValueError()
        value = raw.lower() == "true"
    elif isinstance(default, int):
        value = int(raw)
    elif name == "exclude_globs":
        value = [part.strip() for part in raw.split(",") if part.strip()]
    elif name == "prefix" and not valid_prefix(raw):
        raise ValueError()
    if name not in _overrides(cls, {name: value}):
        raise ValueError()
    return value


_KEYS = [f.name for f in fields(Config) if f.name != "limits"] + ["limits." + f.name for f in fields(Limits)]
SETTABLE: Dict[str, Callable[[str], object]] = {k: partial(_parse_value, k) for k in _KEYS}


def check(key: str, value: str) -> Optional[str]:
    """A reason code when `key` is not a setting or `value` is not one of its choices."""
    if key not in SETTABLE:
        return "unknown-key"
    try:
        SETTABLE[key](value)
    except (ValueError, TypeError):
        return "bad-value"
    return None


def write(path: Path, changes: Mapping[str, str], lock_path: Path,
          wait_s: float = LOCK_WAIT_S) -> Optional[str]:
    """Set the given settings in the file at `path`, and mark the settings offered, keeping
    every other key, in one atomic write made while holding the lock at `lock_path`, so two
    changes never lose each other.
    A reason code when a change is not allowed, the file is unreadable (it is then left as it
    is), or the lock stayed busy for `wait_s` seconds (0: tried once) or was taken over before
    the write (`store-busy`)."""
    for key, value in changes.items():
        code = check(key, value)
        if code is not None:
            return code
    lock = Lock(lock_path, LOCK_STALE_S)
    deadline = time.monotonic() + wait_s
    while not lock.acquire():
        if time.monotonic() >= deadline:
            return "store-busy"
        time.sleep(LOCK_STEP_S)
    try:
        data = _read(path)
        if data is None:
            return "config-unreadable"
        for key, value in changes.items():
            if key.startswith("limits."):
                previous = data.get("limits")
                nested = dict(previous) if isinstance(previous, dict) else {}
                nested[key[7:]] = SETTABLE[key](value)
                data["limits"] = nested
            else:
                data[key] = SETTABLE[key](value)
        data[INITIALIZED] = True
        if not lock.held():  # taken over as stale while this change waited: write nothing
            return "store-busy"
        atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=True) + "\n")
    finally:
        lock.release()
    return None


def walk_through(cfg: Config, stdin: TextIO, say: Callable[[str], None],
                 ask: Callable[[str], None]) -> Dict[str, str]:
    """Ask for each setting on a terminal; the settings the person changed. An empty answer
    keeps the current value, an invalid one is asked again (a few times), and the end of the
    input stops the questions."""
    chosen = {}  # type: Dict[str, str]
    for key, choices in CHOICES.items():
        say("")
        say(MEANINGS[key])
        for _ in range(PROMPT_TRIES):
            ask("%s [%s] (now %s): " % (key, " | ".join(choices), getattr(cfg, key)))
            line = stdin.readline()
            if not line:
                return chosen
            answer = line.strip()
            if not answer:
                break
            if answer in choices:
                if answer != getattr(cfg, key):
                    chosen[key] = answer
                break
    return chosen
