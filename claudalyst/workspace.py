"""Workspaces: a folder outside Git that holds Git repositories.

A session that starts in a folder outside Git (a `path` repository, `Repo.git_top` false) also
gets the learnings of the Git repositories below it: the folder's direct subfolders, and their
subfolders, that hold a `.git` entry. Hidden folders and links are never entered, a folder that
is itself a repository is not searched further, and the number of folders looked at, the
repositories kept and the time spent asking git are all bounded, so a session start in a large
folder stays short. The home folder and the file system root are never workspaces.

A lesson is filed under the repository its evidence worked in (`target`), or under the
workspace when its evidence shows no single repository. A session started inside one
of the repositories loads that repository's learnings, not the workspace's own.
"""

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from .git import run_git
from .identity import Repo, inside, resolve_repo

MAX_DEPTH = 2  # the workspace's subfolders, and theirs
MAX_FOLDERS = 400  # subfolders looked at in all
MAX_MEMBERS = 64  # repositories kept
RESOLVE_BUDGET_S = 1.0  # time spent asking git about the repositories found
_SKIPPED = frozenset({"node_modules", "__pycache__", "venv"})


@dataclass(frozen=True)
class Member:
    """A Git repository inside a workspace. `label` is its folder relative to the workspace,
    with `/` between the parts."""

    repo: Repo
    label: str


def _same(a: str, b: str) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def eligible(repo: Repo, home: Optional[Path]) -> bool:
    """True when the repository can hold others: a folder outside Git that is neither the home
    folder nor the file system root."""
    if repo.git_top or repo.kind != "path":
        return False
    root = repo.root
    if os.path.dirname(root) == root:
        return False
    return home is None or not _same(root, str(home))


def _subfolders(folder: str) -> List[str]:
    """The names of the folder's visible subfolders, sorted; links are left out."""
    try:
        with os.scandir(folder) as entries:
            return sorted(e.name for e in entries
                          if not e.name.startswith(".") and e.name not in _SKIPPED
                          and e.is_dir(follow_symlinks=False))
    except OSError:
        return []


def candidates(root: str, max_depth: int = MAX_DEPTH,
               max_folders: int = MAX_FOLDERS) -> List[Tuple[str, str]]:
    """`(path, label)` of each folder below `root`, breadth first and sorted, that holds a
    `.git` entry (a folder, or the file of a linked work tree or submodule)."""
    found = []  # type: List[Tuple[str, str]]
    level = [(root, "")]
    looked = 0
    for _ in range(max_depth):
        below = []  # type: List[Tuple[str, str]]
        for folder, label in level:
            for name in _subfolders(folder):
                looked += 1
                if looked > max_folders:
                    return found
                path = os.path.join(folder, name)
                rel = label + "/" + name if label else name
                if os.path.lexists(os.path.join(path, ".git")):
                    found.append((path, rel))
                else:
                    below.append((path, rel))
        level = below
    return found


class Deadline:
    """`git` held to a deadline: each call gets at most the time left, and none starts once it
    has passed. `cut` records a call that was refused, or that failed once it had run for all
    the shortened time it was given (a timeout), since a repository resolved from part of its
    answers could take another identity. A call that fails sooner (a repository with no
    `origin`) is an ordinary answer."""

    def __init__(self, git: Callable[..., Optional[str]], clock: Callable[[], float],
                 deadline: float) -> None:
        self.git, self.clock, self.deadline = git, clock, deadline
        self.cut = False

    def __call__(self, cwd: str, *args: str, timeout: float = 5.0) -> Optional[str]:
        left = self.deadline - self.clock()
        if left <= 0:
            self.cut = True
            return None
        limit = min(timeout, left)
        start = self.clock()
        out = self.git(cwd, *args, timeout=limit)
        if out is None and limit < timeout and self.clock() - start >= limit:
            self.cut = True
        return out


def discover(repo: Repo, home: Optional[Path], timeout: float,
             git: Callable[..., Optional[str]] = run_git,
             clock: Callable[[], float] = time.monotonic,
             budget: float = RESOLVE_BUDGET_S,
             max_members: int = MAX_MEMBERS) -> List[Member]:
    """The Git repositories inside the workspace `repo`, sorted by label; none when it cannot
    hold any (`eligible`). A folder is kept only when git names it as its own top folder; two
    folders of one repository (two clones of a remote) keep the first. Git gets `budget`
    seconds in all (`Deadline`); a folder whose resolution it cut short is left out."""
    if not eligible(repo, home):
        return []
    members = []  # type: List[Member]
    seen = {repo.id}
    held = Deadline(git, clock, clock() + budget)
    for path, label in candidates(repo.root):
        if len(members) >= max_members or clock() >= held.deadline:
            break
        held.cut = False
        found = resolve_repo(path, held, timeout=timeout)
        if held.cut or not found.git_top or found.id in seen or not inside(found.root, path):
            continue
        if not _same(found.root, path):
            continue  # a folder inside a repository whose top folder is elsewhere
        seen.add(found.id)
        members.append(Member(found, label))
    return members
