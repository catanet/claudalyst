"""Whether weekly upkeep should start: the upkeep facts a hook needs.

This module imports only the database and path modules, so a hook can check it without loading
the runner or the pipeline.
"""

import math
import os
import sqlite3
from typing import Optional

from . import db
from .paths import StorePaths

LAST_KEY = "upkeep-last"    # meta key: when upkeep last finished, in seconds since the epoch
TRIED_KEY = "upkeep-tried"  # meta key: when upkeep last started
LOCK_NAME = "upkeep.lock"
LOCK_STALE_S = 600.0
RETRY_S = 3600.0            # least wait after an attempt before the next one starts
DAY_S = 86400.0


def _seconds(conn: sqlite3.Connection, key: str) -> Optional[float]:
    """The stored time, or None when absent or not a finite number."""
    raw = db.meta_get(conn, key)
    try:
        value = float(raw) if raw is not None else None
    except ValueError:
        return None
    return value if value is not None and math.isfinite(value) else None


def interval_elapsed(conn: sqlite3.Connection, now: float, interval_days: int) -> bool:
    """True when upkeep never finished, its record lies further ahead than the interval (the
    clock was set back), or at least `interval_days` have passed since it finished. A recent
    attempt is not looked at: `run_upkeep` uses this once it holds the lock."""
    last = _seconds(conn, LAST_KEY)
    if last is None:
        return True
    wait = max(interval_days, 0) * DAY_S
    elapsed = now - last
    return elapsed >= wait or elapsed < -wait


def due(conn: sqlite3.Connection, now: float, interval_days: int) -> bool:
    """True when upkeep should start now: not within `RETRY_S` of the last attempt, which a
    failed run leaves behind, and `interval_elapsed`."""
    tried = _seconds(conn, TRIED_KEY)
    if tried is not None and 0 <= now - tried < RETRY_S:
        return False
    return interval_elapsed(conn, now, interval_days)


def running(paths: StorePaths, now: float) -> bool:
    """True when `locks/upkeep.lock` exists and was written or refreshed within its stale window."""
    try:
        age = now - os.stat(str(paths.locks / LOCK_NAME)).st_mtime
    except OSError:
        return False
    return abs(age) < LOCK_STALE_S
