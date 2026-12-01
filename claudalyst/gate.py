"""Gate and skip rules: what is never screened and which sessions are never learned from.

Both are decided in code before any model runs. A segment with no turn from a
person is never screened, and a worker's own session, a subagent's session, a
paused repository and an excluded repository are never learned from.
"""

import fnmatch
import os
import re
import sys
from dataclasses import dataclass
from typing import Iterable, List, Mapping, Optional, Sequence, Union

from claudalyst.identity import Repo
from claudalyst.transcript import HUMAN_SOURCES, Event


@dataclass
class SegmentStats:
    human_turns: int
    typed_turns: int
    slash: int
    errors: int
    skill_loads: int


def segment_stats(events: List[Event]) -> SegmentStats:
    """Count a segment's turns. An accepted suggestion is a human turn (a person
    accepted it) but not a typed turn: its words were the model's. A slash command counts only
    when it loads a skill; a built-in command such as `/help` carries no lesson."""
    human = typed = slash = errors = skills = 0
    for n, e in enumerate(events):
        if e.kind == "user":
            if e.src in HUMAN_SOURCES:
                human += 1
                if e.typed:
                    typed += 1
            elif e.src == "slash":
                after = events[n + 1] if n + 1 < len(events) else None
                if after is not None and after.kind == "skill" and after.how == "user":
                    slash += 1
        elif e.kind == "error":
            errors += 1
        elif e.kind == "skill":
            skills += 1
    return SegmentStats(human, typed, slash, errors, skills)


def gate(stats: SegmentStats, min_user_turns: int) -> Optional[str]:
    """Return a skip reason, or None when the segment is worth screening.

    Only text a person typed counts as a human turn here: accepted suggestions,
    paste-only turns and denials with no reason carry none, so such a segment
    is never screened.
    """
    if stats.typed_turns == 0:
        return "no-human-turn"
    if (stats.human_turns + stats.slash < min_user_turns
            and stats.errors == 0 and stats.skill_loads == 0):
        return "too-small"
    return None


def _norm(path: Optional[str]) -> str:
    """Forward slashes and no trailing separator (a lone root stays)."""
    p = (path or "").replace("\\", "/")
    return p.rstrip("/") or p[:1]


def _case_insensitive() -> bool:
    return os.name == "nt" or sys.platform == "darwin"


def _excluded(repo: Repo, globs: Union[str, Iterable[str]]) -> bool:
    if isinstance(globs, str):
        globs = [globs]
    fold = (lambda t: t.casefold()) if _case_insensitive() else (lambda t: t)
    targets = [fold(t) for t in (_norm(repo.root), _norm(repo.identity)) if t]
    for g in globs:
        if not isinstance(g, str) or not g.strip():
            continue
        pattern = fold(_norm(g.strip()))
        if pattern and any(fnmatch.fnmatchcase(t, pattern) for t in targets):
            return True
    return False


def skip_reason(env: Mapping[str, str], transcript_path: Optional[str], repo: Repo,
                paused: bool, exclude_globs: Union[str, Sequence[str]],
                agent_id: Optional[str] = None) -> Optional[str]:
    """Return why a session is never learned from, or None."""
    if env.get("CLAUDALYST_WORKER") == "1":
        return "worker"
    if agent_id or (transcript_path
                    and "subagents" in re.split(r"[\\/]", transcript_path)):
        return "subagent"
    if paused:
        return "paused"
    if _excluded(repo, exclude_globs):
        return "excluded"
    return None
