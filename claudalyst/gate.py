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
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Union

from claudalyst.identity import Repo, resolve_repo
from claudalyst.transcript import HUMAN_SOURCES, Event, session_cwd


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


def has_exclude_globs(exclude_globs: Union[str, Sequence[str]]) -> bool:
    """True when any exclude glob is set (a blank one counts for nothing)."""
    globs = [exclude_globs] if isinstance(exclude_globs, str) else exclude_globs
    return any(isinstance(g, str) and g.strip() for g in globs)


def path_excluded(folder: str, exclude_globs: Union[str, Sequence[str]]) -> bool:
    """True when `folder` or a folder above it matches an exclude glob, judged without git: the
    judgment for a folder whose top folder git cannot tell, which may exclude more than git
    would have."""
    named = [folder] + [str(parent) for parent in Path(folder).parents]
    return any(_excluded(Repo("", "path", above, above, None), exclude_globs) for above in named)


def runs_excluded(transcript_path: str, session_id: str,
                  exclude_globs: Union[str, Sequence[str]], timeout: Optional[float] = None,
                  known: Optional[Dict[str, bool]] = None,
                  resolved: Optional[Dict[str, Repo]] = None) -> bool:
    """True when the folder a session runs in (`transcript.session_cwd`: the one its
    transcript's newest records name, or its first records when the newest name none it can
    read) resolves now to an excluded repository. A session is picked by its repository, which
    two checkouts of it share, so only its own folder tells whether it runs in one excluded by
    its path. A folder that is gone (a removed checkout) has no top folder git can tell, so it
    counts as excluded, with no git call, when it or a folder above it matches an exclude glob
    (`path_excluded`), which may exclude more than git would have (a glob on the repository's
    identity matches every checkout of it alike, so the caller's own repository answers for
    that). A folder that exists but for which git gives no top folder (git failed or timed out,
    or the folder lies in no repository) is judged by its path and the folders above it too.
    False when no folder is named, and without exclude globs, when nothing is read and git
    never runs.
    `known` keeps, per folder, what was found, so git runs once for each; a caller may seed it
    with a folder it already judged. `resolved` keeps, per folder, what git resolved it to, read
    before git runs. `timeout` bounds each git call, `identity.resolve_repo`'s own
    bound when None."""
    if not has_exclude_globs(exclude_globs):
        return False
    globs = [exclude_globs] if isinstance(exclude_globs, str) else exclude_globs
    folder = session_cwd(Path(transcript_path), session_id)
    if folder is None:
        return False
    if known is not None and folder in known:
        return known[folder]
    if not os.path.isdir(folder):  # a removed checkout: only a path glob can tell
        found = path_excluded(folder, globs)
    else:  # git's own timeout per call (`resolve_repo`) unless the caller gives one
        repo = resolved.get(folder) if resolved is not None else None
        if repo is None:
            repo = (resolve_repo(folder) if timeout is None
                    else resolve_repo(folder, timeout=timeout))
            if resolved is not None:
                resolved[folder] = repo
        # A plain-path answer without a git folder: git told no top folder.
        found = _excluded(repo, globs) or (repo.kind == "path" and repo.common_dir is None
                                           and path_excluded(folder, globs))
    if known is not None:
        known[folder] = found
    return found
