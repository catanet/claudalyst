"""Repository profile: tags read from manifest files by code alone.

The scanner only reads files. It never runs anything from a repository, and
reads every file through a chain of folders opened one at a time from the
repository root (`safedir`): a link anywhere on the way, a file that is not a
plain file, or one with more than one hard link is skipped. It also skips files
that are invalid or oversized, and caps how much it reads; a file it could not
read for any other reason marks the scan partial. Every tag value comes from an
untrusted file, so one function builds every tag and drops, never repairs, a
value outside a strict character class.

Workspace entries are matched folder by folder: `*`, `?` and `[...]` within one
segment, and `**` for any depth up to MAX_GLOB_DEPTH below where it stands
(folders that hold a manifest only; hidden folders and `node_modules` are not
entered). Brace sets (`{a,b}`) are expanded first, one level deep; an entry the
matcher does not support (nested or unbalanced braces) marks the scan partial.
"""

import fnmatch
import hashlib
import itertools
import json
import os
import re
import stat
import unicodedata
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Match, Optional, Pattern, Set, Tuple

from .safedir import Dir, Unsafe, walk

MAX_FILE_BYTES = 256 * 1024
MAX_DEPS = 15
MAX_TAGS = 60
MAX_WORKSPACES = 50
MAX_PATTERNS = 100
MAX_LIST_ENTRIES = 20000
MAX_VALUE_LINES = 5000
MAX_OPEN_KIND_TAGS = 3
MAX_README_BYTES = 64 * 1024
MAX_GLOB_DEPTH = 3  # folders a `**` workspace entry descends below where it stands

_KINDS = ("lang", "pm", "fw", "tool", "solc", "ci", "dep", "node")
_VALUE = re.compile(r"^[A-Za-z0-9@][A-Za-z0-9@/._+-]{0,63}$")
_SOLC_VALUE = re.compile(r"^[0-9]{1,2}\.[0-9]{1,3}$")
_NODE_VALUE = re.compile(r"^[0-9]{1,3}$")

_LOCKFILES = {
    "pnpm-lock.yaml": "pnpm", "yarn.lock": "yarn", "package-lock.json": "npm",
    "npm-shrinkwrap.json": "npm", "bun.lockb": "bun", "bun.lock": "bun",
    "Cargo.lock": "cargo", "poetry.lock": "poetry", "uv.lock": "uv",
    "Pipfile.lock": "pipenv", "Gemfile.lock": "bundler", "composer.lock": "composer",
    "go.sum": "go",
}
_JS_FRAMEWORKS = {
    "next": "next", "nuxt": "nuxt", "react": "react", "vue": "vue", "svelte": "svelte",
    "@sveltejs/kit": "sveltekit", "astro": "astro", "express": "express",
    "@nestjs/core": "nestjs", "fastify": "fastify", "@remix-run/react": "remix",
    "@angular/core": "angular", "vite": "vite",
}
_PY_FRAMEWORKS = {"django": "django", "flask": "flask", "fastapi": "fastapi"}
_PACKAGE_MANAGER = re.compile(r"^([A-Za-z0-9-]{1,32})(@[A-Za-z0-9._+-]{0,64})?$")
_NODE_RANGE = re.compile(r"^\s*(?:>=|\^|~|=|v)?\s*([0-9]{1,3})(?:\.(?:[0-9]+|x|\*)){0,2}\s*$")
_VERSION = re.compile(r"([0-9]+)\.([0-9]+)")
_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9_.\-]*)")
_QUOTED = re.compile(r"""["']([^"'\r\n]+)["']""")
_GEM = re.compile(r"""^[ \t]*gem[ \t]+["']([^"'\r\n]+)["']""", re.M)
_SOLIDITY_STRING = re.compile(r"""\bsolidity\s*[:=]\s*["']([0-9]+)\.([0-9]+)""")
_SOLIDITY_BLOCK = re.compile(r"""\bsolidity\s*[:=]\s*\{""")
_BLOCK_VERSION = re.compile(r"""\bversion\s*:\s*["']([0-9]+)\.([0-9]+)""")


@dataclass
class Profile:
    tags: List[str] = field(default_factory=list)
    fingerprint: str = ""
    partial: bool = False


def _tag(kind: str, value: object) -> Optional[str]:
    """The only way a tag is built: a fixed kind and a value in a strict class."""
    if kind not in _KINDS or not isinstance(value, str):
        return None
    if kind == "solc":
        ok = _SOLC_VALUE.fullmatch(value)
    elif kind == "node":
        ok = _NODE_VALUE.fullmatch(value)
    else:
        ok = _VALUE.fullmatch(value)
    return kind + ":" + value if ok else None


# ---- safe reading --------------------------------------------------------

ABSENT = "absent"  # missing, a link, not a plain file, hard-linked, or behind a link
TOO_BIG = "too-big"
FAILED = "failed"  # any other read error
READ = "read"
_GONE = (FileNotFoundError, NotADirectoryError, Unsafe)


def _parts(rel: str) -> List[str]:
    return [part for part in rel.split("/") if part]


def _fetch(root: Path, rel: str, cap: int = MAX_FILE_BYTES,
           strict: bool = True) -> Tuple[Optional[bytes], str]:
    """(bytes, outcome) for root/rel, read through folders opened one at a time.

    A file over the cap is TOO_BIG, or truncated when strict is False."""
    parts = _parts(rel)
    if not parts:
        return None, ABSENT
    try:
        with ExitStack() as stack:
            base = stack.enter_context(Dir.root(str(root)))
            parent = walk(base, parts[:-1], stack, False)
            st = None if parent is None else parent.stat(parts[-1])
            if parent is None or st is None or not stat.S_ISREG(st.st_mode) \
                    or st.st_nlink > 1:
                return None, ABSENT
            if strict and st.st_size > cap:
                return None, TOO_BIG
            data = parent.read(parts[-1], cap=cap, truncate=not strict)
    except _GONE:
        return None, ABSENT
    except OSError:
        return None, FAILED
    return (data, READ) if data is not None else (None, ABSENT)


def _read(root: Path, rel: str, cap: int = MAX_FILE_BYTES, strict: bool = True) -> Optional[bytes]:
    """File bytes, or None unless a plain file inside the root can be read."""
    return _fetch(root, rel, cap, strict)[0]


def _entries(root: Path, rel_dir: str, budget: int) -> Tuple[List[Tuple[str, bool]], bool, bool]:
    """([(name, is a plain folder)], budget ran out, failed) for a folder inside the root.

    At most `budget` entries are read. A missing folder, or one behind a link, has none."""
    found = []  # type: List[Tuple[str, bool]]
    try:
        with ExitStack() as stack:
            base = stack.enter_context(Dir.root(str(root)))
            folder = walk(base, _parts(rel_dir), stack, False)
            if folder is None:
                return found, False, False
            names = stack.enter_context(closing(folder.names()))
            for name in itertools.islice(names, budget):
                st = folder.stat(name)
                found.append((name, st is not None and stat.S_ISDIR(st.st_mode)))
            cut = next(names, None) is not None
    except _GONE:
        return [], False, False
    except OSError:
        return found, False, True
    return found, cut, False


def _is_dir(root: Path, rel: str) -> bool:
    """Whether root/rel is a folder reached without a link."""
    try:
        with ExitStack() as stack:
            base = stack.enter_context(Dir.root(str(root)))
            return walk(base, _parts(rel), stack, False) is not None
    except (OSError, Unsafe):
        return False


def _text(data: Optional[bytes]) -> Optional[str]:
    if data is None:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _json(data: Optional[bytes]) -> Optional[dict]:
    text = _text(data)
    if text is None:
        return None
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _join(rel_dir: str, name: str) -> str:
    return rel_dir + "/" + name if rel_dir else name


class _Collected:
    """What a scan gathers, plus the budgets it spends."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.tags = set()  # type: Set[str]
        self.deps = set()  # type: Set[str]
        # Each fingerprinted file's path, to the sha256 digest of its bytes.
        self.hashed = {}  # type: Dict[str, bytes]
        self.absent = set()  # type: Set[str]  # files seen missing, which must stay missing
        self.entries_left = MAX_LIST_ENTRIES
        self.partial = False
        self.toml_cache = {}  # type: Dict[str, Dict[str, Dict[str, str]]]
        self.listed = {}  # type: Dict[str, List[Tuple[str, bool]]]

    def toml(self, rel: str, text: str) -> Dict[str, Dict[str, str]]:
        """Parsed TOML for a file, parsed once; a cut-short read marks the scan partial."""
        if rel not in self.toml_cache:
            sections, cut = _toml(text)
            self.toml_cache[rel] = sections
            if cut:
                self.partial = True
        return self.toml_cache[rel]

    def add(self, kind: str, value: object) -> None:
        tag = _tag(kind, value)
        if tag is not None:
            self.tags.add(tag)

    def add_dep(self, name: object) -> None:
        if _tag("dep", name) is not None:
            self.deps.add(str(name))

    def peek(self, rel: str) -> Optional[bytes]:
        """A file's bytes; None if unreadable. One too big or failing marks the scan partial,
        and so does one read after it was seen missing: what was parsed before it appeared
        left out what it holds."""
        data, outcome = _fetch(self.root, rel)
        if outcome in (TOO_BIG, FAILED):
            self.partial = True
        if data is None:
            self.absent.add(rel)
        elif rel in self.absent:
            self.partial = True
        return data

    def read(self, rel: str) -> Optional[bytes]:
        """Like peek, for a manifest: the digest of its bytes is remembered for the
        fingerprint. A file read again whose bytes changed, or that is gone, meanwhile marks
        the scan partial, since what was parsed from the first read may not match the bytes
        fingerprinted."""
        data = self.peek(rel)
        if data is None:
            if rel in self.hashed:
                self.partial = True
        else:
            digest = hashlib.sha256(data).digest()
            if self.hashed.get(rel, digest) != digest:
                self.partial = True
            self.hashed[rel] = digest
        return data

    def lockfile(self, rel: str) -> bool:
        """Whether a plain file inside the root exists; contributes its path only."""
        parts = _parts(rel)
        folder, name = "/".join(parts[:-1]), parts[-1]
        found = any(n == name and not d for n, d in self.entries(folder)) and (
            _fetch(self.root, rel, cap=0, strict=False)[1] == READ)
        if found:
            self.hashed[rel] = hashlib.sha256(b"").digest()
        return found

    def entries(self, rel_dir: str) -> List[Tuple[str, bool]]:
        """(name, is a folder) of a folder inside the root, sorted, within the shared entry
        budget; each folder is read once."""
        if rel_dir not in self.listed:
            found, cut, failed = _entries(self.root, rel_dir, max(self.entries_left, 0))
            self.entries_left -= len(found)
            if cut or failed:
                self.partial = True
            self.listed[rel_dir] = sorted(found)
        return self.listed[rel_dir]

    def listdir(self, rel_dir: str) -> List[str]:
        """Entry names of a folder inside the root, within the shared entry budget."""
        return [name for name, _ in self.entries(rel_dir)]

    def subdirs(self, rel_dir: str) -> List[str]:
        """The plain folders in a folder, hidden ones and `node_modules` left out."""
        return [name for name, is_dir in self.entries(rel_dir)
                if is_dir and not name.startswith(".") and name != "node_modules"]


# ---- small TOML and YAML readers ------------------------------------------
# Handled: [section] headers, `key = value` lines, arrays that span lines,
# quoted strings. Not handled: multi-line strings, inline tables that span
# lines, dotted keys outside a header, quoted section names, YAML flow
# mappings, anchors, and nested YAML structures.

def _scan_quotes(line: str):
    """Yield (index, char) for each character outside a quoted string.

    A backslash escapes the next character inside a double-quoted string.
    """
    quote = ""
    index, size = 0, len(line)
    while index < size:
        char = line[index]
        if quote:
            if char == "\\" and quote == '"':
                index += 1
            elif char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        else:
            yield index, char
        index += 1


def _strip_comment(line: str) -> str:
    for index, char in _scan_quotes(line):
        if char == "#":
            return line[:index]
    return line


def _depth_delta(line: str) -> int:
    """Net `[` minus `]` on one line, ignoring brackets inside quotes."""
    delta = 0
    for _, char in _scan_quotes(line):
        if char == "[":
            delta += 1
        elif char == "]":
            delta -= 1
    return delta


_HEADER = re.compile(r"""\[\[?[A-Za-z0-9_.\-"' ]+\]\]?""")


def _toml(text: str) -> Tuple[Dict[str, Dict[str, str]], bool]:
    """(section name to {key: raw value text}, whether reading was cut short).

    Runs in time linear in the text: a running bracket depth is updated from each
    new line only. A value spans at most MAX_VALUE_LINES lines; past that the rest
    of the value is skipped up to its closing bracket or the next section header,
    reading continues, and the result is marked cut short, as is an array left
    open at the end of the file.
    """
    sections = {"": {}}  # type: Dict[str, Dict[str, str]]
    current = ""
    pending_key = None  # type: Optional[str]
    parts = []  # type: List[str]
    depth = 0
    skipping = False
    cut = False
    for raw in text.splitlines():
        line = _strip_comment(raw).strip()
        if pending_key is not None:
            if skipping and _HEADER.fullmatch(line):
                pending_key, skipping = None, False
            else:
                depth += _depth_delta(line)
                if not skipping:
                    parts.append(line)
                if depth <= 0:
                    if not skipping:
                        sections[current][pending_key] = " ".join(parts)
                    pending_key, skipping = None, False
                elif not skipping and len(parts) > MAX_VALUE_LINES:
                    sections[current][pending_key] = " ".join(parts)
                    skipping, cut = True, True
                continue
        if not line:
            continue
        if line.startswith("[") and line.endswith("]") and "=" not in line:
            current = line.strip("[]").strip()
            sections.setdefault(current, {})
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip().strip("\"'"), value.strip()
        if value.startswith("["):
            depth = _depth_delta(value)
            if depth > 0:
                pending_key, parts = key, [value]
                continue
        sections[current][key] = value
    if pending_key is not None:
        if not skipping:
            sections[current][pending_key] = " ".join(parts)
        cut = True
    return sections, cut


def _strings(value: str) -> List[str]:
    return _QUOTED.findall(value)


def _flow_list(value: str) -> Optional[List[str]]:
    """The entries of a one-line YAML flow list (`[a, 'b']`), quoted or plain; None when the
    brackets do not close on the line."""
    if not value.endswith("]") or _depth_delta(value) != 0:
        return None
    inner = value[1:-1]
    found, start = [], 0
    for index, char in itertools.chain(_scan_quotes(inner), [(len(inner), ",")]):
        if char == ",":
            entry = inner[start:index].strip()
            if len(entry) > 1 and entry[0] == entry[-1] and entry[0] in "\"'":
                entry = entry[1:-1]
            if entry:
                found.append(entry)
            start = index + 1
    return found


def _yaml_packages(text: str) -> Tuple[List[str], bool]:
    """(entries under a top-level `packages:` key, whether some could not be read). The key
    holds a block list or a one-line inline list; an inline list spanning lines is not read
    and marks the result incomplete."""
    found = []  # type: List[str]
    inside = False
    cut = False
    for raw in text.splitlines():
        line = _strip_comment(raw).rstrip()
        if not line.strip():
            continue
        if not line.startswith((" ", "\t", "-")):
            inside = line.startswith("packages:")
            value = line.partition(":")[2].strip() if inside else ""
            if value.startswith("["):
                entries = _flow_list(value)
                if entries is None:
                    cut = True
                else:
                    found.extend(entries)
            continue
        if inside:
            stripped = line.strip()
            if stripped.startswith("-"):
                item = stripped[1:].strip().strip("\"'")
                if item:
                    found.append(item)
    return found, cut


# ---- workspaces -----------------------------------------------------------

def _normalize(pattern: object) -> Optional[Tuple[bool, str]]:
    """(negated, relative pattern) with `./`, repeated and trailing slashes removed.

    None for anything absolute, drive-lettered, containing `..`, or empty.
    """
    if not isinstance(pattern, str):
        return None
    text = pattern.strip().replace("\\", "/")
    negated = text.startswith("!")
    if negated:
        text = text[1:].strip()
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return None
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return negated, "/".join(parts)


_MANIFESTS = frozenset((
    "package.json", "Cargo.toml", "pyproject.toml", "go.mod", "Gemfile", "composer.json",
    "pom.xml", "foundry.toml", "build.gradle", "build.gradle.kts"))


def _descend(out: _Collected, start: List[str]) -> List[str]:
    """`start` and the folders below it, at most MAX_GLOB_DEPTH deep, each once; deeper
    folders mark the scan partial."""
    found = list(start)
    frontier = start
    for _ in range(MAX_GLOB_DEPTH):
        frontier = list(dict.fromkeys(
            _join(rel, name) for rel in frontier for name in out.subdirs(rel)))
        found.extend(frontier)
    if any(out.subdirs(rel) for rel in frontier):
        out.partial = True
    return list(dict.fromkeys(found))


def _match(out: _Collected, pattern: str) -> List[str]:
    """Folders inside the root that a workspace entry names, segment by segment."""
    parts = pattern.split("/")
    if any("{" in part or "}" in part or ("**" in part and part != "**") for part in parts):
        out.partial = True  # not supported: brace sets, `**` inside a name
        return []
    current = [""]
    for part in parts:
        if part == "**":
            current = _descend(out, current)
        elif any(ch in part for ch in "*?["):
            current = [_join(rel, name) for rel in current for name in out.subdirs(rel)
                       if fnmatch.fnmatchcase(name, part)]
        else:
            current = [_join(rel, part) for rel in current]
        current = list(dict.fromkeys(current))  # one entry per folder, whatever the path to it
    found = [rel for rel in current if rel and _is_dir(out.root, rel)]
    if "**" in parts:
        found = [rel for rel in found if _MANIFESTS & set(out.listdir(rel))]
    return found


_BRACE_SET = re.compile(r"\{([^{}]*)\}")


def _expand(pattern: object) -> Optional[List[object]]:
    """The alternatives a workspace entry's brace sets name (`{a,b}/*` gives `a/*` and
    `b/*`), one level only; None for nested or unbalanced braces, or for more than
    MAX_PATTERNS alternatives. An entry that is not text is returned as it is."""
    if not isinstance(pattern, str) or "{" not in pattern and "}" not in pattern:
        return [pattern]
    pieces = _BRACE_SET.split(pattern)  # odd positions hold the sets' contents
    if any("{" in text or "}" in text for text in pieces[0::2]):
        return None
    choices = [piece.split(",") if index % 2 else [piece]
               for index, piece in enumerate(pieces)]
    count = 1
    for options in choices:
        count *= len(options)
        if count > MAX_PATTERNS:
            return None
    return ["".join(combo) for combo in itertools.product(*choices)]


def _resolve(out: _Collected, patterns: Iterable[object]) -> Dict[str, str]:
    """Workspace folders by relative path; a `!` entry removes earlier matches. At most
    MAX_PATTERNS entries of each sign are kept, so exclusions listed after a full set of
    members still apply."""
    seen = set()  # type: Set[Tuple[bool, str]]
    ordered = []  # type: List[Tuple[bool, str]]
    kept = {False: 0, True: 0}
    for entry in patterns:
        alternatives = _expand(entry)
        if alternatives is None:
            out.partial = True
            continue
        for pattern in alternatives:
            norm = _normalize(pattern)
            if norm is None or norm in seen:
                continue
            if kept[norm[0]] >= MAX_PATTERNS:
                out.partial = True
                continue
            kept[norm[0]] += 1
            seen.add(norm)
            ordered.append(norm)
    chosen = {}  # type: Dict[str, str]
    for negated, pattern in ordered:
        for rel in _match(out, pattern):
            if negated:
                chosen.pop(rel, None)
            else:
                chosen.setdefault(rel, rel)
    return chosen


def _workspace_dirs(out: _Collected) -> List[str]:
    found = {}  # type: Dict[str, str]
    pkg = _json(out.read("package.json"))
    ws = pkg.get("workspaces") if pkg is not None else None
    if isinstance(ws, dict):
        ws = ws.get("packages")
    if isinstance(ws, list):
        found.update(_resolve(out, ws))
    text = _text(out.peek("pnpm-workspace.yaml"))
    if text is not None:
        packages, cut = _yaml_packages(text)
        out.partial = out.partial or cut
        found.update(_resolve(out, packages))
    text = _text(out.read("Cargo.toml"))
    if text is not None:
        workspace = out.toml("Cargo.toml", text).get("workspace", {})
        members = _strings(workspace.get("members", ""))
        excluded = _strings(workspace.get("exclude", ""))
        if len(members) > MAX_PATTERNS or len(excluded) > MAX_PATTERNS:
            out.partial = True
        patterns = members[:MAX_PATTERNS]
        patterns += ["!" + item for item in excluded[:MAX_PATTERNS]]
        found.update(_resolve(out, patterns))
    rels = sorted(set(found.values()))
    if len(rels) > MAX_WORKSPACES:
        out.partial = True
    return rels[:MAX_WORKSPACES]


# ---- one folder -----------------------------------------------------------

def _solc_tag(out: _Collected, major: str, minor: str) -> None:
    out.add("solc", "%s.%s" % (major, minor))


_REGEX_AFTER = frozenset("=(,:;[!&|?{+-*%<>~^\n")
# A word that ends in a word character but still expects an expression, so a `/` after it
# opens a regex. `yield` and `await` act as operators in generator and async bodies, which is
# far likelier than a variable of that name being divided. `of` counts only in a `for (...)`
# header (see `_FOR_OF`): elsewhere it is a plain name, and `of / 2 // it's` read as a regex
# would swallow the setting after it. A word after a member access (`.`, `?.` or `.#`, with
# whitespace or comments between) is a property name, not a keyword.
_EXPRESSION_KEYWORDS = frozenset((
    "return", "typeof", "instanceof", "in", "new", "delete", "void", "throw", "case", "do",
    "else", "yield", "await"))
_WORD_END = re.compile(r"(?<![\w$])([A-Za-z_$][\w$]*)\Z")
_FOR_OF = re.compile(r"(?<![\w$#])for\s*(?:await\s*)?\(\s*(?:(?:const|let|var)\s+)?[\w$.\[\]{}:,\s]*\Z")


def _after_member(text: str, start: int) -> bool:
    """True when the word that starts at `start` follows a member access: a `.` (which also
    ends `?.`), an optional `#` for a private name, and whitespace, newlines, `/* */`
    comments or a `//` comment that ends the line before."""
    pos = start - 1
    if pos >= 0 and text[pos] == "#":
        pos -= 1
    while pos >= 0:
        char = text[pos]
        if char == "\n":
            line_start = text.rfind("\n", 0, pos) + 1
            comment = text.find("//", line_start, pos)
            pos = (comment if comment >= 0 else pos) - 1
        elif char.isspace():
            pos -= 1
        elif text.startswith("*/", pos - 1):
            opener = text.rfind("/*", 0, pos - 1)
            if opener < 0:
                return False
            pos = opener - 1
        else:
            return char == "."
    return False


def _keyword_before(text: str, back: int) -> bool:
    """True when the word that ends at `back` is a keyword that expects an expression: not a
    property name (see `_after_member`) and not a plain name."""
    word = _WORD_END.search(text, max(back - 10, 0), back + 1)
    if word is None or _after_member(text, word.start(1)):
        return False
    name = word.group(1)
    if name == "of":
        header = _FOR_OF.search(text, max(word.start(1) - 120, 0), word.start(1))
        return header is not None and not _after_member(text, header.start())
    return name in _EXPRESSION_KEYWORDS


def _regex_end(text: str, index: int) -> int:
    """Index just past a regex literal that starts at the `/` at `index`, or -1 when that
    `/` is not one: a literal follows an operator or a line start, closes on its line, and
    may hold quotes and `/` inside a `[...]` class."""
    back = index - 1
    while back >= 0 and text[back] in " \t":
        back -= 1
    if back >= 0 and text[back] not in _REGEX_AFTER:
        if not _keyword_before(text, back):
            return -1
    if back >= 1 and text[back] in "+-" and text[back - 1] == text[back]:
        return -1  # a postfix `++` or `--` ends an operand, so the `/` divides
    size, pos, in_class = len(text), index + 1, False
    while pos < size and text[pos] != "\n":
        char = text[pos]
        if char == "\\":
            pos += 1
        elif char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "/" and not in_class:
            return pos + 1
        pos += 1
    return -1


def _strip_js_comments(text: str) -> str:
    """Remove `//` and `/* */` comments that sit outside string literals."""
    result = []  # type: List[str]
    quote = ""
    index, size = 0, len(text)
    while index < size:
        char = text[index]
        if quote:
            result.append(char)
            if char == "\\" and index + 1 < size:
                result.append(text[index + 1])
                index += 1
            elif char == quote:
                quote = ""
        elif char in "\"'`":
            quote = char
            result.append(char)
        elif text.startswith("//", index):
            end = text.find("\n", index)
            index = size if end < 0 else end - 1
        elif text.startswith("/*", index):
            end = text.find("*/", index + 2)
            index = size if end < 0 else end + 1
            result.append(" ")
        elif char == "/" and _regex_end(text, index) > 0:
            end = _regex_end(text, index)
            result.append(text[index:end])
            index = end - 1
        else:
            result.append(char)
        index += 1
    return "".join(result)


def _balanced_end(text: str, start: int) -> int:
    """Index just past the `}` that closes the `{` at start (outside strings)."""
    depth = 0
    quote = ""
    index, size = start, len(text)
    while index < size:
        char = text[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = ""
        elif char in "\"'`":
            quote = char
        elif char == "/" and _regex_end(text, index) > 0:
            index = _regex_end(text, index) - 1
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return size


def _in_strings(text: str) -> bytearray:
    """For each index of the text, 1 when it lies inside a string literal (its quotes
    included), using the quote rules of `_balanced_end`."""
    inside = bytearray(len(text))
    quote = ""
    index, size = 0, len(text)
    while index < size:
        char = text[index]
        if quote:
            inside[index] = 1
            if char == "\\" and index + 1 < size:
                index += 1
                inside[index] = 1
            elif char == quote:
                quote = ""
        elif char in "\"'`":
            quote = char
            inside[index] = 1
        elif char == "/" and _regex_end(text, index) > 0:
            end = _regex_end(text, index)
            inside[index:end] = b"\x01" * (end - index)
            index = end - 1
        index += 1
    return inside


def _first_in_code(pattern: Pattern[str], text: str, inside: bytearray, start: int = 0,
                   end: Optional[int] = None) -> Optional[Match[str]]:
    """The first match of the pattern in text[start:end] that starts outside a string."""
    for match in pattern.finditer(text, start, len(text) if end is None else end):
        if not inside[match.start()]:
            return match
    return None


def _hardhat_solc(text: str, out: _Collected) -> None:
    """The version from a `solidity` setting only: a string, or `version:` in its block. A
    setting written inside a string literal is not one."""
    text = _strip_js_comments(text)
    inside = _in_strings(text)
    match = _first_in_code(_SOLIDITY_STRING, text, inside)
    if match:
        _solc_tag(out, match.group(1), match.group(2))
        return
    block = _first_in_code(_SOLIDITY_BLOCK, text, inside)
    if block:
        start = block.end() - 1
        found = _first_in_code(_BLOCK_VERSION, text, inside, start, _balanced_end(text, start))
        if found:
            _solc_tag(out, found.group(1), found.group(2))


def _python_deps(specs: Iterable[str], out: _Collected) -> None:
    for spec in specs:
        match = _NAME.match(spec)
        if not match:
            continue
        name = match.group(1).lower()
        out.add_dep(name)
        if name in _PY_FRAMEWORKS:
            out.add("fw", _PY_FRAMEWORKS[name])


def _go_deps(text: str, out: _Collected) -> None:
    in_block = False
    for raw in text.splitlines():
        line = _strip_comment(raw).strip()
        if line.startswith("require ("):
            in_block = True
        elif in_block and line == ")":
            in_block = False
        elif in_block and line:
            out.add_dep(line.split()[0])
        elif line.startswith("require ") and "(" not in line:
            parts = line.split()
            if len(parts) > 1:
                out.add_dep(parts[1])


def _scan_node(out: _Collected, rel_dir: str) -> None:
    pkg = _json(out.read(_join(rel_dir, "package.json")))
    if pkg is None:
        return
    out.add("lang", "javascript")
    deps = pkg.get("dependencies")
    deps = deps if isinstance(deps, dict) else {}
    dev = pkg.get("devDependencies")
    dev = dev if isinstance(dev, dict) else {}
    for name in deps:
        out.add_dep(name)
        if name in _JS_FRAMEWORKS:
            out.add("fw", _JS_FRAMEWORKS[name])
    for name in list(deps) + list(dev):
        if name == "typescript":
            out.add("lang", "typescript")
        elif name == "hardhat":
            out.add("tool", "hardhat")
    manager = pkg.get("packageManager")
    match = _PACKAGE_MANAGER.fullmatch(manager) if isinstance(manager, str) else None
    if match:
        out.add("pm", match.group(1).lower())
    engines = pkg.get("engines")
    node = engines.get("node") if isinstance(engines, dict) else None
    match = _NODE_RANGE.fullmatch(node) if isinstance(node, str) else None
    if match:
        out.add("node", match.group(1))


def _scan_dir(out: _Collected, rel_dir: str) -> None:
    names = out.listdir(rel_dir)

    def read(name: str) -> Optional[bytes]:
        return out.read(_join(rel_dir, name))

    _scan_node(out, rel_dir)
    if read("tsconfig.json") is not None:
        out.add("lang", "typescript")
    for name, manager in _LOCKFILES.items():
        if out.lockfile(_join(rel_dir, name)):
            out.add("pm", manager)

    text = _text(read("foundry.toml"))
    if text is not None:
        out.add("tool", "foundry")
        out.add("lang", "solidity")
        for section in out.toml(_join(rel_dir, "foundry.toml"), text).values():
            for key in ("solc", "solc_version"):
                match = _VERSION.search(section.get(key, ""))
                if match:
                    _solc_tag(out, match.group(1), match.group(2))
    for name in names:
        if name.startswith("hardhat.config."):
            data = read(name)
            if data is not None:
                out.add("tool", "hardhat")
                out.add("lang", "solidity")
                text = _text(data)
                if text is not None:
                    _hardhat_solc(text, out)

    text = _text(read("Cargo.toml"))
    if text is not None:
        out.add("lang", "rust")
        out.add("pm", "cargo")
        for section, values in out.toml(_join(rel_dir, "Cargo.toml"), text).items():
            if section == "dependencies":
                for key in values:
                    out.add_dep(key)
            elif section.startswith("dependencies."):
                out.add_dep(section.split(".", 1)[1].strip("\"'"))

    data = read("pyproject.toml")
    if data is not None:
        out.add("lang", "python")
        text = _text(data)
        if text is not None:
            sections = out.toml(_join(rel_dir, "pyproject.toml"), text)
            specs = _strings(sections.get("project", {}).get("dependencies", ""))
            poetry = sections.get("tool.poetry.dependencies", {})
            specs.extend(key for key in poetry if key.lower() != "python")
            _python_deps(specs, out)
            if "tool.poetry" in sections:
                out.add("pm", "poetry")
            if "tool.uv" in sections:
                out.add("pm", "uv")
    for name in names:
        if re.fullmatch(r"requirements.*\.txt", name, re.I):
            data = read(name)
            if data is not None:
                out.add("lang", "python")
                text = _text(data)
                if text is not None:
                    lines = (_strip_comment(x).strip() for x in text.splitlines())
                    _python_deps([ln for ln in lines if ln and not ln.startswith("-")], out)

    data = read("go.mod")
    if data is not None:
        out.add("lang", "go")
        text = _text(data)
        if text is not None:
            _go_deps(text, out)

    data = read("Gemfile")
    if data is not None:
        out.add("lang", "ruby")
        for match in _GEM.finditer(_text(data) or ""):
            out.add_dep(match.group(1))
    data = read("composer.json")
    if data is not None:
        out.add("lang", "php")
        require = (_json(data) or {}).get("require")
        if isinstance(require, dict):
            for key in require:
                if isinstance(key, str) and key.lower() != "php" and not key.startswith("ext-"):
                    out.add_dep(key)
    if read("pom.xml") is not None:
        out.add("lang", "java")
        out.add("pm", "maven")
    for name in names:
        if name.startswith("build.gradle") and read(name) is not None:
            out.add("lang", "java")
            out.add("pm", "gradle")
    for name in names:
        if name.lower() == "dockerfile" and read(name) is not None:
            out.add("tool", "docker")


def _scan_ci(out: _Collected) -> None:
    for name in out.listdir(".github/workflows"):
        if name.endswith((".yml", ".yaml")) and out.read(".github/workflows/" + name) is not None:
            out.add("ci", "github-actions")
    for name, ci in ((".gitlab-ci.yml", "gitlab"), (".travis.yml", "travis"),
                     ("Jenkinsfile", "jenkins"), (".circleci/config.yml", "circleci"),
                     ("azure-pipelines.yml", "azure-pipelines")):
        if out.read(name) is not None:
            out.add("ci", ci)


# ---- public API -----------------------------------------------------------

def scan(root: Path) -> Profile:
    """Tags and a manifest fingerprint for the repository at root.

    The fingerprint covers the paths and bytes of the manifests that were read;
    a lockfile contributes only its path, because lockfiles change too often to
    be worth rebuilding the profile on. `partial` is set when a manifest raised
    or a budget ran out, so the caller can avoid storing the result as complete.
    """
    root = Path(root)
    try:
        real_root = root.resolve()
    except (OSError, RuntimeError):
        real_root = root
    out = _Collected(real_root)
    try:
        folders = [""] + _workspace_dirs(out)
    except (OSError, ValueError, RecursionError):
        folders = [""]
        out.partial = True
    for rel_dir in folders:
        try:
            _scan_dir(out, rel_dir)
        except (OSError, ValueError, RecursionError, TypeError, AttributeError, KeyError):
            out.partial = True
    try:
        _scan_ci(out)
    except (OSError, ValueError, RecursionError):
        out.partial = True
    fixed = []  # type: List[str]
    taken = {"node": 0, "solc": 0}
    for tag in sorted(out.tags):
        kind = tag.split(":", 1)[0]
        if kind in taken:
            taken[kind] += 1
            if taken[kind] > MAX_OPEN_KIND_TAGS:
                out.partial = True
                continue
        fixed.append(tag)
    if len(fixed) > MAX_TAGS:
        fixed = fixed[:MAX_TAGS]
        out.partial = True
    wanted = ["dep:" + name for name in sorted(out.deps, key=lambda n: (n.lower(), n))[:MAX_DEPS]]
    room = MAX_TAGS - len(fixed)
    if len(wanted) > room:
        wanted = wanted[:room]
        out.partial = True
    ordered = sorted(fixed + wanted)
    digest = hashlib.sha256()
    for rel in sorted(out.hashed):
        digest.update(os.fsencode(rel) + b"\0")
        digest.update(out.hashed[rel])
    return Profile(tags=ordered, fingerprint=digest.hexdigest(), partial=out.partial)


def _readme_read(root: Path, limit: int = MAX_README_BYTES) -> Tuple[Optional[bytes], bool]:
    """(the first README file among the first MAX_LIST_ENTRIES entries of the root, whether
    the folder, a README in it or the rest of a longer listing could not be read)."""
    try:
        real_root = Path(root).resolve()
        with Dir.root(str(real_root)) as folder, closing(folder.names()) as listing:
            names = list(itertools.islice(listing, MAX_LIST_ENTRIES + 1))
    except (OSError, RuntimeError):
        return None, True
    failed = len(names) > MAX_LIST_ENTRIES
    names = sorted(names[:MAX_LIST_ENTRIES])
    for name in names:
        if name.lower().split(".")[0] == "readme":
            data, outcome = _fetch(real_root, name, cap=limit, strict=False)
            if data is not None:
                return data, failed
            failed = failed or outcome == FAILED
    return None, failed


def _readme(root: Path, limit: int = MAX_README_BYTES) -> Optional[bytes]:
    """The first README file among the first MAX_LIST_ENTRIES entries of the root."""
    return _readme_read(root, limit)[0]


def readme_absent(root: Path) -> bool:
    """Whether the repository is confirmed to have no README: none was found and nothing
    that could be one failed to read."""
    data, failed = _readme_read(root)
    return data is None and not failed


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _opening_text(data: bytes, limit: int) -> Optional[str]:
    """The first `limit` characters of README bytes `data`, or None.

    Control characters other than newline and tab are removed; bytes that look
    binary give None.
    """
    if limit <= 0:
        return None
    if data[:1024].decode("utf-8", errors="replace").count("�") > 3:
        return None
    text = data.decode("utf-8", errors="replace").replace("\u2028", "\n").replace("\u2029", "\n")
    text = _CONTROL.sub("", text)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf").strip()
    # Keep badge URLs and layout tags outside the character budget for prose.
    text = re.sub(r"<[a-zA-Z/][^<>]*>", "", text)
    lines = (line.strip() for line in text.splitlines()
             if not line.lstrip().startswith(("![", "[![")))
    return "\n".join(line for line in lines if line)[:limit] or None


def readme_opening(root: Path, limit: int) -> Optional[str]:
    """The first `limit` characters of the README, or None when there is none.

    Control characters other than newline and tab are removed; a file that looks
    binary gives None.
    """
    data = _readme(root)
    return None if data is None else _opening_text(data, limit)


def readme_hash(root: Path) -> Optional[str]:
    data = _readme(root)
    return hashlib.sha256(data).hexdigest() if data is not None else None


def readme_state(root: Path, limit: int) -> Tuple[Optional[str], Optional[str]]:
    """(the README's hash, its opening as readme_opening gives it), both from one read.

    (None, None) when there is no README.
    """
    data = _readme(root)
    if data is None:
        return None, None
    return hashlib.sha256(data).hexdigest(), _opening_text(data, limit)


def environment_tag(platform: object) -> str:
    """The `os:` tag for a platform name. `linux`, `wsl`, `darwin` and `win32` map to
    `os:linux`, `os:wsl`, `os:macos` and `os:windows`; any other text that, with ASCII
    letters lowercased, is a valid tag value gives `os:<that name>`; anything else (not
    text, or not a valid value) gives `os:unknown`."""
    known = {"linux": "os:linux", "wsl": "os:wsl", "darwin": "os:macos",
             "win32": "os:windows"}
    if isinstance(platform, str):
        if platform in known:
            return known[platform]
        name = "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in platform)
        if _VALUE.fullmatch(name):
            return "os:" + name
    return "os:unknown"
