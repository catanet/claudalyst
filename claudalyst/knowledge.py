"""Read-only view of the knowledge Claude Code already loads: CLAUDE.md files and the memory index.

Nothing here writes. A file is read through a verified chain: the given root is opened, and
each folder below it is opened relative to the one before without following a link
(`safedir.walk`), so no part of the path below the root can be a symlink, even one swapped in
while the file is read; the file itself is opened the same way and read only when the open
handle is a regular file with a single link. At most MAX_READ_BYTES are read; the text is
scrubbed and clipped. Anything missing or unreadable yields "(none)".

Besides the repository's root `CLAUDE.md` and `.claude/CLAUDE.md` and the user's `CLAUDE.md`,
the `CLAUDE.md` of each folder between the root and the session's working folder is read, at
most MAX_ANCESTORS of them (the ones nearest the working folder).
"""

from contextlib import ExitStack
from pathlib import Path
from typing import List, Optional, Tuple

from claudalyst.safedir import Dir, Unsafe, walk
from claudalyst.scrub import scrub

NONE = "(none)"
MAX_READ_BYTES = 65536
CLAUDE_MD_LIMIT = 6000
MEMORY_LIMIT = 8000
MAX_ANCESTORS = 8

def _read_limited(folder: Dir, name: str, limit: int) -> bytes:
    """At most `limit` bytes of the plain file `name` in the open folder; OSError otherwise."""
    data = folder.read(name, limit, truncate=True)
    if data is None:
        raise OSError("not a plain file")
    return data


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 3].rstrip() + "..."


def _read(root: Optional[Path], parts: Tuple[str, ...], home: str, label: str = "") -> str:
    if root is None or not parts:
        return ""
    try:
        with ExitStack() as stack:
            base = stack.enter_context(Dir.root(str(root)))
            parent = walk(base, list(parts[:-1]), stack, False)
            if parent is None or parent.stat(parts[-1]) is None:
                return ""
            data = _read_limited(parent, parts[-1], MAX_READ_BYTES)
    except (OSError, ValueError, Unsafe):
        return ""
    text = data.decode("utf-8", errors="replace").replace("\x00", "")
    text = scrub(text, home).strip()
    return "[%s]\n%s" % (label, text) if label and text else text


def _combine(texts: List[str], limit: int) -> str:
    joined = "\n\n".join(t for t in texts if t)
    return _clip(joined, limit) if joined else NONE


def _between(repo_root: Path, cwd: Optional[str]) -> List[Tuple[str, ...]]:
    """The folders below the root on the way to `cwd`, as parts relative to the root, nearest
    the root first; at most MAX_ANCESTORS, the ones nearest `cwd`. Empty when `cwd` is not
    inside the root."""
    if not cwd:
        return []
    try:
        parts = Path(cwd).relative_to(repo_root).parts
    except ValueError:
        try:
            parts = Path(cwd).resolve().relative_to(repo_root.resolve()).parts
        except (OSError, ValueError, RuntimeError):
            return []
    if any(p in ("", ".", "..") for p in parts):
        return []
    folders = [tuple(parts[:k]) for k in range(1, len(parts) + 1)]
    return folders[-MAX_ANCESTORS:]


def existing_knowledge(repo_root: Optional[Path], config_root: Path, transcript_path: Optional[str],
                       home: str, cwd: Optional[str] = None) -> Tuple[str, str]:
    """`(claude_md, memory_index)`, each scrubbed, clipped and "(none)" when absent."""
    texts = [
        _read(repo_root, ("CLAUDE.md",), home, "repository CLAUDE.md"),
        _read(repo_root, (".claude", "CLAUDE.md"), home, "repository .claude/CLAUDE.md"),
    ]
    if repo_root is not None:
        for folder in _between(Path(repo_root), cwd):
            label = scrub("CLAUDE.md in " + "/".join(folder), home)
            texts.append(_read(repo_root, folder + ("CLAUDE.md",), home, label))
    texts.append(_read(config_root, ("CLAUDE.md",), home, "user CLAUDE.md"))
    claude_md = _combine(texts, CLAUDE_MD_LIMIT)
    folder_of = Path(transcript_path).parent if transcript_path else None
    memory = _combine([_read(folder_of, ("memory", "MEMORY.md"), home)], MEMORY_LIMIT)
    return claude_md, memory
