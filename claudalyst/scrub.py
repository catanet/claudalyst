"""Secret and home-path scrubbing for everything stored or logged."""

import math
import os
import re
from collections import Counter
from typing import Dict, List, Optional, Pattern, Sequence, Tuple, Union

from claudalyst.paths import _qualified, spellings

REDACTED = "[REDACTED]"

_LABELS = (r"api[_-]?key|secret|token|password|passwd|authorization|credentials?"
           r"|private[_-]?key|mnemonic")

# (name, pattern, replacement). Replacements keep the non-secret context.
_PATTERNS: List[Tuple[str, Pattern, str]] = [
    ("private-key-block", re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"),
     REDACTED),
    ("connection-string", re.compile(
        r"((?<![\w+.-])[A-Za-z][\w+.-]{0,30}://[^\s:/@]*:)(?!\[REDACTED\]@)[^\s/]+(@)"),
     r"\1" + REDACTED + r"\2"),
    ("openai-style-key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), REDACTED),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), REDACTED),
    ("github-pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), REDACTED),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b"), REDACTED),
    ("slack-token", re.compile(r"\bxox[a-z]-[A-Za-z0-9-]{10,}"), REDACTED),
    ("jwt", re.compile(r"\beyJ[\w-]+\.eyJ[\w-]+\.[\w-]+"), REDACTED),
    ("hex-key", re.compile(r"(?<![0-9A-Za-z])(?:0x)?[0-9a-fA-F]{64}(?![0-9A-Za-z])"), REDACTED),
    ("mnemonic-phrase", re.compile(
        r"(?i)((?:mnemonic|seed)\w*[\"']?\s*[:=]\s*[\"']?)(?:[a-z]+\s+){11,23}[a-z]+"),
     r"\1" + REDACTED),
    ("labeled-value", re.compile(
        r"(?i)((?:" + _LABELS + r")\w*[\"']?\s*[:=]\s*)(?![\"']?\[REDACTED\])"
        r"(?:\"[^\"\n]*\"|'[^'\n]*'|[\"']?(?:(?:Bearer|Basic|Token)\s+)?[^\s\"',;]+)"),
     r"\1" + REDACTED),
]

# High-entropy layer. A run is a maximal stretch of base64, base64url and path
# characters; it holds one secret, one path, or a secret with attached path
# context. Each run gets one decision and is either kept or redacted whole, so no
# piece of a secret is left behind.
_RUN = re.compile(r"[A-Za-z0-9+/_=-]{32,}")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_PART = re.compile(r"[+_=-]+|[^+_=-]+")
_SEPARATORS = re.compile(r"[+_=-]+")
_HEX_PART = re.compile(r"[0-9a-fA-F]{7,}")
_TOKEN = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+|[^A-Za-z0-9]+")
_VOWEL = re.compile(r"[aeiouyAEIOUY]")
_CONSONANTS = re.compile(r"[^aeiouyAEIOUY]{5,}")
# Vowelless abbreviations common in paths, read as words.
_ABBREVIATIONS = frozenset((
    "bk cfg cjs cmd cpp crt css ctx dll dns dst dts gz hpp htm html http https js jsx "
    "md mjs ms msg npm pkg png pnpm rpc rs sbt sql src srv ssh ssl std svc svg tgz "
    "tls tmp ts tsx txt ws www xml").split())
# Best-effort last layer: random letter-and-digit tokens scoring just under this are missed.
_ENTROPY_MIN = 4.2
_RESIDUE_MIN = 32


def _entropy(text: str) -> float:
    counts = Counter(text)
    total = len(text)
    return -sum(n / total * math.log2(n / total) for n in counts.values())


def _strip_hashes(segment: str) -> str:
    """The segment without UUIDs and hex parts of 7+ digits (commit hashes)."""
    segment = _UUID.sub("", segment)
    return "".join(p for p in _PART.findall(segment) if not _HEX_PART.fullmatch(p))


def _is_word(token: str) -> bool:
    """A letter token with a vowel and no run of five consonants, or a known abbreviation."""
    if token.lower() in _ABBREVIATIONS:
        return True
    return bool(_VOWEL.search(token)) and not _CONSONANTS.search(token)


def _reads_as_words(segment: str) -> bool:
    """True if a path segment reads as identifier words, not random characters.

    Strict form: every letter sits in a word, an uppercase acronym, or a
    one-letter unit next to digits (`4K`, `v3`), with at most one two-letter
    word. Long form, for segments of 16+ characters: words average four letters
    and at most 30% of letters break the strict form. Either way at most one
    digit group sits between letters.
    """
    tokens = _TOKEN.findall(segment)
    glued = short = junk = letters = words = 0
    for i, tok in enumerate(tokens):
        prev = tokens[i - 1][:1] if i else ""
        nxt = tokens[i + 1][:1] if i + 1 < len(tokens) else ""
        if tok[0].isdigit():
            if prev.isalpha() and nxt.isalpha():
                glued += 1
            continue
        if not tok[0].isalpha():
            continue
        words += 1
        letters += len(tok)
        if len(tok) == 1:
            if not (prev.isdigit() or nxt.isdigit()):
                junk += 1
            continue
        if not tok.isupper() and not _is_word(tok):
            junk += len(tok)
        if len(tok) == 2:
            short += 1
    if glued > 1:
        return False
    if junk == 0 and short <= 1:
        return True
    return len(segment) >= 16 and letters >= 4 * words and junk <= 0.3 * letters


def _is_plain(segment: str) -> bool:
    """True if every part is words of 3+ letters or acronyms, digits only at its end."""
    for part in _SEPARATORS.split(segment):
        tokens = _TOKEN.findall(part)
        for i, tok in enumerate(tokens):
            if tok[0].isdigit():
                if i != len(tokens) - 1:
                    return False
            elif tok.isupper():
                if len(tok) < 2:
                    return False
            elif len(tok) < 3 or not _is_word(tok):
                return False
    return True


def _run_is_secret(run: str) -> bool:
    """One decision over a whole run.

    Hashes and UUIDs are removed first. Segments that read as words are path
    context and are left out, except a segment between two random-looking ones,
    and a segment next to a random-looking one unless it is plain words (`tokens`,
    `services`): those are pieces of a slashed token. The run is a secret if what
    remains has 32+ characters and entropy of at least 4.2 bits per character.
    """
    segments = [s for s in (_strip_hashes(s) for s in run.split("/")) if s]
    wordy = [_reads_as_words(s) for s in segments]
    last = len(segments) - 1
    residue = []
    for i, segment in enumerate(segments):
        left = i > 0 and not wordy[i - 1]
        right = i < last and not wordy[i + 1]
        if (not wordy[i] or (left and right)
                or ((left or right) and not _is_plain(segment))):
            residue.append(segment)
    body = "".join(residue)
    return len(body) >= _RESIDUE_MIN and _entropy(body) >= _ENTROPY_MIN


def _redact_run(match: "re.Match") -> str:
    return REDACTED if _run_is_secret(match.group(0)) else match.group(0)


Homes = Union[str, Sequence[str]]  # one home folder, or every one the process knows


def _home_forms(home: str) -> List[str]:
    """Every spelling of `home` (`paths.spellings`: as given, normalized and link-resolved), or
    just `home` when it is not an absolute path of this system. Resolved again on every call:
    a home link pointed elsewhere while the process runs is scrubbed by its new target."""
    if os.path.isabs(home) and _qualified(home):
        return spellings(home)
    return [home]


def _home_regex(homes: Homes) -> Optional[Pattern]:
    """One pattern for every spelling of every home (`_home_forms`), longest first, so a home
    nested in another is replaced whole. A drive-letter home matches in any case."""
    forms = {}  # type: Dict[str, bool]
    for home in ([homes] if isinstance(homes, str) else homes):
        home = (home or "").rstrip("/\\")
        if len(home) < 2:
            continue
        for spelled in _home_forms(home):
            spelled = spelled.rstrip("/\\")
            if len(spelled) < 2:
                continue  # a link or `..` that leads to the root must not match every path
            back = spelled.replace("/", "\\")
            fold = bool(re.match(r"[A-Za-z]:", spelled))
            for form in (spelled, spelled.replace("\\", "/"), back, back.replace("\\", "\\\\")):
                forms[form] = forms.get(form, False) or fold
    if not forms:
        return None
    body = "|".join(("(?i:" + re.escape(f) + ")") if forms[f] else re.escape(f)
                    for f in sorted(forms, key=len, reverse=True))
    return re.compile("(?:" + body + r")(?![\w.-])")


def scrub(text: str, home: Homes) -> str:
    """Remove secrets and replace the home folder (or each of several) with `~`.

    The home folder is replaced before the high-entropy layer, so a redaction
    can never cut into the home path.
    """
    for _name, pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    home_re = _home_regex(home)
    if home_re is not None:
        text = home_re.sub("~", text)
    return _RUN.sub(_redact_run, text)


def find_secret(text: str) -> Optional[str]:
    """Name of the first secret pattern that matches, else None."""
    for name, pattern, _repl in _PATTERNS:
        if pattern.search(text):
            return name
    for match in _RUN.finditer(text):
        if _run_is_secret(match.group(0)):
            return "high-entropy"
    return None


_HOME_PATTERNS = [
    re.compile(r"(?<![\w.])/(?:home|Users)/[^/\s]+"),
    re.compile(r"(?<![\w.])/root(?:/|\b)"),
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]+Users[\\/]+[^\\/\s]+", re.IGNORECASE),
    re.compile(r"(?<![\w.])/mnt/[A-Za-z]/Users/[^/\s]+", re.IGNORECASE),
]


def has_home_path(text: str, home: Homes) -> bool:
    """True if the text holds an absolute home path."""
    home_re = _home_regex(home)
    if home_re is not None and home_re.search(text):
        return True
    return any(p.search(text) for p in _HOME_PATTERNS)
