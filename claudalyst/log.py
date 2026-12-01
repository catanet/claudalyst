"""Scrubbed, size-rotated JSON-lines log in the store."""

import json
import os
import time
from pathlib import Path
from typing import Any

from claudalyst.paths import StorePaths
from claudalyst.scrub import scrub

LOG_NAME = "claudalyst.log"
MAX_BYTES = 1024 * 1024


def _clean(value: Any, home: str) -> Any:
    if isinstance(value, str):
        return scrub(value, home)
    if isinstance(value, dict):
        return {scrub(str(k), home): _clean(v, home) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v, home) for v in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return scrub(str(value), home)


def log(paths: StorePaths, event: str, **fields: Any) -> None:
    """Append one scrubbed JSON line; rotate past 1 MB; never raise.

    Nothing is written before the store root exists: this never creates it. The log
    file is created readable by its owner only.
    """
    try:
        home = str(Path.home())
        record = {"ts": round(time.time(), 3), "event": event}
        record.update(fields)
        line = json.dumps(_clean(record, home), ensure_ascii=False, sort_keys=True)
        if not paths.root.is_dir():
            return
        paths.logs.mkdir(mode=0o700, exist_ok=True)
        target = paths.logs / LOG_NAME
        try:
            if target.stat().st_size > MAX_BYTES:
                os.replace(str(target), str(paths.logs / (LOG_NAME + ".1")))
        except OSError:
            pass
        fd = os.open(str(target), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except Exception:
        pass
