"""Which repository a lesson is about.

A session often works outside the folder it started in: Claude moves into another repository
and edits its files, from a workspace folder that holds several repositories or from one
repository into its neighbor. A lesson is filed under the repository it is about, when its
evidence shows one. For each USER line a candidate cites, the exchange around it counts: the
events from the previous USER line to the next one, the cited line's own included. In each
exchange the files edited there decide when there are any; otherwise the working folders the
records name. Each is resolved to the Git repository that holds it (`Owners`). When every one
of them, across all the cited exchanges, lies in the same repository, the lesson is filed
there; when they point at a folder outside Git, at several repositories or at nothing, it
stays with the session's own repository.
"""

import os
import time
from typing import Callable, Dict, List, Optional, Sequence

from .git import run_git
from .identity import Repo, inside, resolve_repo
from .transcript import Event
from .workspace import Deadline

MAX_FOLDERS = 64  # folders resolved per segment
_UP_MAX = 64  # parent folders tried for a path whose own folder is gone


class Owners:
    """The Git repository that holds a path, resolved once per folder and cached: the folder
    of a file (or the path itself when it is a folder), or the nearest parent that still
    exists. None for a folder outside Git, one outside the top folder its repository names,
    one whose resolution the `budget` cut short (`workspace.Deadline`), and every folder once
    `max_folders` were resolved or `budget` seconds passed."""

    def __init__(self, timeout: float, budget: float,
                 git: Callable[..., Optional[str]] = run_git,
                 clock: Callable[[], float] = time.monotonic,
                 max_folders: int = MAX_FOLDERS) -> None:
        self.timeout, self.budget, self.git, self.clock = timeout, budget, git, clock
        self.max_folders = max_folders
        self.held = None  # type: Optional[Deadline]
        self.found = {}  # type: Dict[str, Optional[Repo]]

    @staticmethod
    def _folder(path: str) -> Optional[str]:
        folder = path if os.path.isdir(path) else os.path.dirname(path)
        for _ in range(_UP_MAX):
            if not folder or os.path.isdir(folder):
                return folder or None
            parent = os.path.dirname(folder)
            if parent == folder:
                return None
            folder = parent
        return None

    def __call__(self, path: str) -> Optional[Repo]:
        if not path or "\x00" in path or not os.path.isabs(path):
            return None
        folder = self._folder(os.path.normpath(path))
        if folder is None:
            return None
        if folder not in self.found:
            if self.held is None:
                self.held = Deadline(self.git, self.clock, self.clock() + self.budget)
            if len(self.found) >= self.max_folders or self.clock() >= self.held.deadline:
                return None
            self.held.cut = False
            repo = resolve_repo(folder, self.held, timeout=self.timeout)
            fits = repo.git_top and not self.held.cut and inside(repo.root, folder)
            self.found[folder] = repo if fits else None
        return self.found[folder]


def _exchange(events: Sequence[Event], index: int, users: Sequence[int]) -> Sequence[Event]:
    """The events from the USER line before `index` (left out) to the one after it (left out)."""
    before = max((u for u in users if u < index), default=-1)
    after = min((u for u in users if u > index), default=len(events))
    return events[before + 1:after]


def route(events: Sequence[Event], user_events: Dict[int, int], evidence: Sequence[int],
          owners: Callable[[str], Optional[Repo]]) -> Optional[Repo]:
    """The one Git repository the cited lines' exchanges all worked in, or None. It may be the
    session's own repository; the caller tells."""
    users = sorted(set(user_events.values()))
    paths = []  # type: List[str]
    for number in evidence:
        index = user_events.get(number) if isinstance(number, int) else None
        if index is None or not 0 <= index < len(events):
            continue
        exchange = _exchange(events, index, users)
        edits = [e.path for e in exchange if e.kind == "edit" and e.path]
        paths += edits or [e.cwd for e in exchange if e.cwd]
    chosen = None  # type: Optional[Repo]
    for path in paths:
        repo = owners(path)
        if repo is None or (chosen is not None and repo.id != chosen.id):
            return None
        chosen = chosen or repo
    return chosen
