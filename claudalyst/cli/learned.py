"""`review`, `proposal`, `confirm`, `remove`, `forget`, `restore`, `accept`, `reject`, `edit` and
`save`: the commands that show and change learned items."""

import json
import sqlite3
from contextlib import closing
from typing import Callable, List, Optional, Sequence, TextIO

from .. import items, review
from ..paths import StorePaths
from .common import (_Context, _PAGE, _Progress, _RECEIPT, _Usage, _ids, _parse, _read_fields,
                     _refuse, _repo, _retrying, _say)


def _review(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    """review [--page N]: the unreviewed items, and page N of the held edits (the first by
    default)."""
    words, options = _parse(args, valued=("--page",))
    page_no = options.get("--page", "1")
    if words or not _PAGE.match(page_no):
        raise _Usage()
    with closing(ctx.connect()) as conn:
        pg = review.page(conn, proposals_page=int(page_no))
        _say(stdout, review.render_page(pg))  # the items are marked only once this is written
        receipt = review.commit_review(conn, pg)
    _say(stdout, "receipt: " + receipt)  # `confirm --all --receipt` takes it
    return 0


def _proposal(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    """proposal ID: what a held edit changes (`review.proposal_text`); it changes nothing."""
    words, _ = _parse(args)
    if len(words) != 1 or not review.valid_proposal_id(words[0]):
        raise _Usage()
    with closing(ctx.connect()) as conn:
        text = review.proposal_text(conn, words[0])
    _say(stdout, text)
    return 0


def _confirm(args: Sequence[str], ctx: _Context, progress: _Progress) -> int:
    words, options = _parse(args, valued=("--receipt",), switches=("--all",))
    receipt = options.get("--receipt")
    if receipt is not None and (not options.get("--all") or not _RECEIPT.match(receipt)):
        raise _Usage()
    if options.get("--all"):
        if words:
            raise _Usage()
        wanted = None  # type: Optional[List[str]]
    else:
        wanted = _ids(words)
    progress.verb = "confirmed"
    with closing(ctx.connect()) as conn:

        def act() -> None:
            review.confirm(conn, wanted, progress.ids, progress.skipped, receipt,
                           paths=ctx.paths)

        _retrying(act)
    # A skipped item of a named list was not confirmed; one of `--all` is only left alone.
    return 1 if progress.skipped and wanted is not None else 0


# An act may report further items it brought back or a merge it left in place.
_Act = Callable[[sqlite3.Connection, StorePaths, str, Optional[str]], Optional[review.Restored]]
# The reason the whole list would be refused, or None.
_Check = Callable[[sqlite3.Connection, List[str], Optional[str]], Optional[str]]


def _check_each(conn: sqlite3.Connection, ids: List[str], repo_id: Optional[str]) -> Optional[str]:
    """`review.check_remove` of each id in turn: the first reason found, or None."""
    for item_id in ids:
        code = review.check_remove(conn, item_id, repo_id)
        if code is not None:
            return code
    return None


def _move(args: Sequence[str], ctx: _Context, progress: _Progress, verb: str, act: _Act,
          check: _Check) -> int:
    """remove, forget and restore: every id is checked first, then each is changed."""
    words, options = _parse(args, valued=("--repo",))
    ids = _ids(words)
    repo_id = _repo(options)
    progress.verb = verb
    with closing(ctx.connect()) as conn:
        code = check(conn, ids, repo_id)
        if code is not None:
            raise review.Refused(code)
        for item_id in ids:
            if item_id in progress.ids:  # already brought back with an earlier item
                continue
            result = []  # type: List[review.Restored]

            def once() -> None:
                result[:] = [r for r in [act(conn, ctx.paths, item_id, repo_id)] if r]

            _retrying(once)
            progress.ids.append(item_id)
            for done in result:
                progress.ids.extend(i for i in done.also if i not in progress.ids)
                if done.left_in_place:
                    progress.left.append(done.left_in_place)
    return 0


def _decide(args: Sequence[str], ctx: _Context, progress: _Progress, accept: bool) -> int:
    """accept and reject: each held edit in turn (`review.accept`, `review.reject`). An accepted
    one prints the id of the item it went to after its own."""
    words, _ = _parse(args)
    if not words or not all(review.valid_proposal_id(w) for w in words):
        raise _Usage()
    progress.verb = "accepted" if accept else "rejected"
    with closing(ctx.connect()) as conn:
        for proposal_id in dict.fromkeys(words):
            target = []  # type: List[str]

            def once() -> None:
                if accept:
                    target[:] = [review.accept(conn, ctx.paths, proposal_id, ctx.cfg,
                                               str(ctx.home))]
                else:
                    review.reject(conn, ctx.paths, proposal_id)

            _retrying(once)
            progress.ids.append(" ".join([proposal_id] + target))
    return 0


def _edit(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    words, _ = _parse(args)
    if len(words) != 1:
        raise _Usage()
    [item_id] = _ids(words)
    with closing(ctx.connect()) as conn:
        item = items.get(conn, item_id)
    if item is None:
        return _refuse(stdout, "unknown-id")
    if item.status not in items.LIVE:
        return _refuse(stdout, "not-live")
    _say(stdout, json.dumps(review.edit_fields(item), ensure_ascii=True, indent=2))
    return 0


def _save(args: Sequence[str], ctx: _Context, stdout: TextIO) -> int:
    words, options = _parse(args, valued=("--file",))
    if len(words) != 1 or not options.get("--file"):
        raise _Usage()
    [item_id] = _ids(words)
    fields, code = _read_fields(options["--file"])
    if fields is None:
        return _refuse(stdout, code or "file-unreadable")
    notices = []  # type: List[str]
    with closing(ctx.connect()) as conn:

        def act() -> None:
            item = items.get(conn, item_id)
            if item is None:
                raise review.Refused("unknown-id")
            if item.status not in items.LIVE:
                raise review.Refused("no-target")
            verdict = review.save(conn, ctx.paths, item_id, fields, ctx.op_context(conn, item))
            if not verdict.ok:
                raise review.Refused(verdict.reason or "refused")
            notices[:] = verdict.warnings + ([verdict.reason] if verdict.reason else [])

        _retrying(act)
    _say(stdout, "saved " + item_id)
    for warning in notices:
        if warning != review.FILES_PENDING:
            _say(stdout, "Saved with a format warning: " + warning)
    if review.FILES_PENDING in notices:
        _say(stdout, "store files pending repair at the next sync " + item_id)
    return 0
