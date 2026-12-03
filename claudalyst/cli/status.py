"""`status`: item counts, recent runs and failures, and the shell account's plan usage and wait."""

import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO, Tuple

from .. import db, deliver, explain
from ..accounts import shell_account
from ..log import LOG_NAME
from ..paths import StorePaths
from ..rules import tilde
from ..scrub import scrub
from .backfill import effectively_paused
from .common import RECENT_FAILURES, RECENT_RUNS, _CODE, _Context, _Usage, _parse, _say


def _counts(conn: sqlite3.Connection, where: str, args: Tuple[Any, ...] = ()
            ) -> Dict[str, Dict[str, int]]:
    """Item counts by kind and status for a fixed `where` clause."""
    out = {}  # type: Dict[str, Dict[str, int]]
    for row in conn.execute("SELECT kind, status, COUNT(*) AS n FROM items WHERE " + where
                            + " GROUP BY kind, status", args):
        out.setdefault(row["kind"], {})[row["status"]] = row["n"]
    return out


def _stamp(at: Optional[float]) -> Optional[str]:
    if at is None:
        return None
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _account_view(key: str, home: Path) -> str:
    """An account key as `default`, a path under the home folder, or a fixed placeholder."""
    shown = tilde(key, home)
    return shown if key == "default" or shown.startswith("~") else "<account>"


def _run_view(row: sqlite3.Row, home: Path) -> Dict[str, Any]:
    """One run as a reason code and times; the stored reason is a class name, never text."""
    reason = row["reason"]
    if reason is not None:
        reason = scrub(reason, str(home))
        if not _CODE.match(reason):
            reason = "other"
    return {"job": row["job_id"], "account": _account_view(db.account_key(row["account"]), home),
            "repo": row["repo_id"], "started": _stamp(row["started"]),
            "finished": _stamp(row["finished"]), "outcome": row["outcome"], "reason": reason}


def _pending_jobs(paths: StorePaths) -> int:
    try:
        return sum(1 for p in paths.jobs_pending.iterdir() if p.suffix == ".json")
    except OSError:
        return 0


def _status(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    if _parse(args)[0]:
        raise _Usage()
    repositories = []  # type: List[Dict[str, Any]]
    everywhere = {}  # type: Dict[str, Dict[str, int]]
    runs = []  # type: List[Dict[str, Any]]
    failures = []  # type: List[Dict[str, Any]]
    plan = None  # type: Optional[Dict[str, Any]]
    locking = None  # type: Optional[Dict[str, Any]]
    if ctx.paths.db.exists():  # a machine without a store gets zero counts and creates nothing
        with closing(ctx.connect()) as conn:
            from ..worker import account_wait, held_until, lock_problem, shown_usage
            acct = shell_account(ctx.env, ctx.home)
            if acct is not None and not acct.skip_reason:
                problem = lock_problem(conn, acct.key)
                if problem is not None:  # file locking keeps a worker from its account lock
                    locking = {"reason": problem[0], "since": _stamp(problem[1]),
                               "message": explain.reason(problem[0])}
                now = time.time()
                until = account_wait(ctx.paths, conn, ctx.cfg, acct.key)
                plan = {"usage": shown_usage(ctx.paths, conn, acct.key, now),
                        "waits_until": until if until > now else None,
                        "credits_paused": held_until(ctx.paths, conn, ctx.cfg, acct.key) > now}
            for repo_id in db.repo_ids(conn):
                row = db.repo_get(conn, repo_id)
                if row is None:
                    continue
                # A pause still open counts: a resume stopped before closing it (`_pause`).
                paused = effectively_paused(conn, row.id, row)
                repositories.append({
                    "id": row.id, "root": tilde(row.root, ctx.home), "paused": paused,
                    "items": _counts(conn, "user_scope = 0 AND id IN "
                                           "(SELECT item_id FROM item_repos WHERE repo_id = ?)",
                                     (row.id,)),
                    "sync_conflicts": deliver.stored_conflicts(conn, row.id)})
            everywhere = _counts(conn, "user_scope = 1")
            runs = [_run_view(r, ctx.home) for r in db.recent_runs(conn, RECENT_RUNS)]
            failures = [_run_view(r, ctx.home) for r in conn.execute(
                "SELECT * FROM runs WHERE reason IS NOT NULL OR outcome IN ('dropped', 'lost') "
                "ORDER BY started DESC, rowid DESC LIMIT ?", (RECENT_FAILURES,))]
    data = {
        "store": tilde(str(ctx.paths.root), ctx.home),
        "log": tilde(str(ctx.paths.logs / LOG_NAME), ctx.home),
        "repositories": repositories,
        "everywhere": everywhere,
        "pending_jobs": _pending_jobs(ctx.paths),
        "plan": plan,
        "locking": locking,
        "runs": runs,
        "failures": failures,
    }  # type: Dict[str, Any]
    _say(stdout, json.dumps(data, ensure_ascii=True, indent=2))
    return 0
