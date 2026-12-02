"""Evidence-based sharing of skills and rules between repositories.

A skill, or a rule about a repository or a stack, learned in one repository reaches another only
when that repository's own session shows it applies. A matching stack never shares anything: it
only decides which items of other repositories are offered to the screener
(`candidates_elsewhere`). Code enforces the rest: a `shared_skill` candidate reaches the writer
only when it cites text the person typed and names an offered item, a `share` operation is
accepted only from such a candidate for that item, and an `unshare` only from a quote-checked
complaint (a `correction` or `skill_feedback` candidate).
"""

import dataclasses
from typing import Iterable, List, Mapping, Optional

from . import items
from .operations import Candidate, Operation, Share, Unshare
from .validate import quote_found

SHARE_TYPE = "shared_skill"
UNSHARE_TYPES = ("correction", "skill_feedback")


def candidates_elsewhere(conn, repo_id: str, tags: Iterable[str], env_tag: str,
                         limit: int) -> List[items.Item]:
    """Live skills, and live rules that are neither user-scoped nor tied to a skill and require
    at least one tag, to offer this repository.

    They come from other repositories, are not in this repository's scope or tombstoned here,
    and have every requirement among `tags` or equal to `env_tag`. At most `limit`, most used
    first, then most evidence, then by id.
    """
    have = list(tags) + ([env_tag] if env_tag else [])
    return items.items_elsewhere(conn, repo_id, have, limit)


def verified_quote(c: Candidate, user_lines: Mapping[int, str]) -> Candidate:
    """The candidate with its quote removed unless it lies inside one of `user_lines` it cites.

    The provenance check verifies the quote of a correction or feedback only; the quote of a
    shared-skill or procedure candidate is kept as evidence, so it is checked here.
    """
    if c.quote is not None and not quote_found(c.quote, user_lines, c.evidence):
        return dataclasses.replace(c, quote=None)
    return c


def operation_problem(op: Operation, c: Candidate) -> Optional[str]:
    """A fixed reason code when the candidate may not yield this operation, else None.

    A shared-skill candidate yields only a `share` of its own target; every other candidate
    yields no `share`; an `unshare` needs a quote-checked complaint (a `correction` or
    `skill_feedback`) whose target is the unshared item.
    """
    if isinstance(op, Share):
        return None if c.type == SHARE_TYPE and c.target == op.id else "bad-candidate"
    if c.type == SHARE_TYPE:
        return "bad-candidate"
    if isinstance(op, Unshare):
        if c.type not in UNSHARE_TYPES:
            return "no-quote"
        if c.target != op.id:
            return "bad-candidate"
    return None
