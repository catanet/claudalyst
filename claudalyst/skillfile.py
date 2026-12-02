"""Skill file format: SKILL.md frontmatter written and parsed without a YAML library.

The frontmatter holds `name`, `description` (one JSON-quoted line) and a
`metadata:` block with the Claudalyst id and version. Only this subset is
supported, which is what round-trips exactly.

`safe_relative_path` is the one check for the name of a supporting file.
"""

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import List, Mapping, Optional

from .fsutil import atomic_write_text

ID_KEY = "claudalyst-id"
VERSION_KEY = "claudalyst-version"
UNCONFIRMED_LINE = ("Learned automatically and not yet confirmed: if it conflicts with "
                    "the user or the repository, follow them and say so.")

_LINE_BREAKS = re.compile(r"\r\n|[\r\n\x0b\x0c\x85\u2028\u2029]")

SKILL_FILE = "SKILL.md"
MAX_PATH_SEGMENTS = 4
MAX_SEGMENT_CHARS = 64
MAX_PATH_CHARS = 200
_SEGMENT = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9._-]*\Z")
_DEVICE_NAMES = frozenset(["con", "prn", "aux", "nul"]
                          + ["com%d" % n for n in range(1, 10)] + ["lpt%d" % n for n in range(1, 10)])


@dataclass
class SkillFile:
    name: str
    description: str
    body: str
    item_id: Optional[str] = None
    version: Optional[int] = None


def _quote(value: str) -> str:
    """JSON string on one line; characters some YAML readers treat as line breaks stay escaped."""
    text = json.dumps(value, ensure_ascii=False)
    for char in ("\x85", "\u2028", "\u2029"):
        text = text.replace(char, "\\u%04x" % ord(char))
    return text


def _unscalar(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith('"'):
        try:
            value = json.loads(raw)
        except ValueError:
            return raw
        return value if isinstance(value, str) else raw
    return raw


def render_skill_md(name: str, description: str, body: str, item_id: str,
                    version: int, unconfirmed: bool) -> str:
    description = _LINE_BREAKS.sub(" ", description)
    head = [
        "---",
        "name: " + _quote(name),
        "description: " + _quote(description),
        "metadata:",
        "  %s: %s" % (ID_KEY, _quote(item_id)),
        "  %s: %d" % (VERSION_KEY, int(version)),
        "---",
        "",
    ]
    parts = [UNCONFIRMED_LINE] if unconfirmed else []
    parts.append(body.replace("\r\n", "\n").replace("\r", "\n").strip("\n"))
    return "\n".join(head) + "\n" + "\n\n".join(parts) + "\n"


def parse_skill_md(text: str) -> Optional[SkillFile]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if not lines or lines[0].rstrip() != "---":
        return None
    end = None
    for index in range(1, len(lines)):
        if lines[index].rstrip() == "---":
            end = index
            break
    if end is None:
        return None
    fields = {}
    meta = {}
    in_meta = False
    for line in lines[1:end]:
        if not line.strip():
            continue
        indented = line[0] in " \t"
        key, sep, value = line.strip().partition(":")
        if not sep:
            continue
        if indented and in_meta:
            meta[key.strip()] = _unscalar(value)
        elif not indented:
            in_meta = key == "metadata" and not value.strip()
            if not in_meta:
                fields[key] = _unscalar(value)
    body = "\n".join(lines[end + 1:]).strip("\n")
    if body == UNCONFIRMED_LINE or body.startswith(UNCONFIRMED_LINE + "\n"):
        body = body[len(UNCONFIRMED_LINE):].strip("\n")
    version = None
    try:
        version = int(meta[VERSION_KEY])
    except (KeyError, ValueError):
        pass
    return SkillFile(name=fields.get("name", ""), description=fields.get("description", ""),
                     body=body, item_id=meta.get(ID_KEY), version=version)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def safe_relative_path(path: str) -> bool:
    """True for the name of a supporting file that is safe on every platform.

    The name is a string of at most MAX_PATH_CHARS characters: one to MAX_PATH_SEGMENTS segments
    joined by `/`, each a plain name of ASCII letters, digits, `.`, `_` and `-` that starts with
    a letter, digit or `_` and does not end with a dot. That leaves out an absolute path, a drive
    letter, a backslash, a colon, a NUL or other control character, an empty, `.` or `..` segment,
    a leading dot, a Windows device name, and `SKILL.md` as the whole name or as the first segment
    (in any letter case), because that name is the skill's own file.
    """
    if not isinstance(path, str) or not 0 < len(path) <= MAX_PATH_CHARS:
        return False
    parts = path.split("/")
    if len(parts) > MAX_PATH_SEGMENTS:
        return False
    for part in parts:
        if len(part) > MAX_SEGMENT_CHARS or _SEGMENT.match(part) is None or part.endswith("."):
            return False
        if part.split(".")[0].casefold() in _DEVICE_NAMES:
            return False
    return parts[0].casefold() != SKILL_FILE.casefold()


def _checked_target(folder: Path, rel: str) -> Path:
    if (not rel or PurePosixPath(rel).is_absolute() or PureWindowsPath(rel).is_absolute()
            or PureWindowsPath(rel).drive or rel.startswith(("/", "\\"))):
        raise ValueError("path must be relative: %r" % rel)
    base = folder.resolve()
    target = (base / rel).resolve()
    if target == base or base not in target.parents:
        raise ValueError("path leaves the skill folder: %r" % rel)
    return target


def write_skill_folder(folder: Path, skill_md: str, files: Mapping[str, str]) -> None:
    """Write SKILL.md and the extra files, each atomically.

    Nothing is written if a path is unsafe, targets SKILL.md, repeats another
    target, or is a parent folder of another target.
    """
    folder = Path(folder)
    skill_target = _checked_target(folder, "SKILL.md")
    targets: List = [(skill_target, skill_md)]
    seen = {str(skill_target).casefold()}
    for rel, text in files.items():
        target = _checked_target(folder, rel)
        key = str(target).casefold()
        if key in seen:
            raise ValueError("target repeats another or is SKILL.md (compared ignoring letter case): %r" % rel)
        seen.add(key)
        targets.append((target, text))
    for key in seen:
        for other in seen:
            if other != key and other.startswith(key + os.sep):
                raise ValueError("target %r is also a folder of another target" % other[len(key):])
    for target, text in targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, text)
