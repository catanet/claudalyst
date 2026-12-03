"""Configuration: defaults, with per-key overrides from a JSON file."""

import json
import re
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .log import log
from .paths import store_paths
from .schemas import MAX_CANDIDATES, _no_duplicates, _reject_constant

PREFIX_MAX = 16
_PREFIX = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*-\Z")


@dataclass(frozen=True)
class Limits:
    reply: int = 600
    command: int = 100
    command_run: int = 6
    error: int = 300
    paste: int = 300
    chunk: int = 60_000


@dataclass(frozen=True)
class Config:
    screen_model: str = "sonnet"
    screen_effort: str = "low"
    write_model: str = "opus"
    write_effort: str = "medium"
    hourly_job_budget: int = 60
    min_user_turns: int = 3
    limits: Limits = Limits()
    candidate_cap: int = 5
    prefix: str = "learned-"
    user_rule_budget: int = 4000
    repo_rule_budget: int = 4000
    trigger_test: bool = True
    exclude_globs: Tuple[str, ...] = ()
    max_skills_per_repo: int = 30
    reclaim_minutes: int = 30
    max_workers: int = 2
    unconfirmed_skill_stale_days: int = 30
    confirmed_skill_stale_days: int = 90
    rule_stale_days: int = 90
    upkeep_interval_days: int = 7
    candidates_elsewhere_max: int = 20
    readme_chars: int = 2000
    model_timeout_s: int = 600
    shared_edits: str = "local"
    edits_confirm: str = "yes"
    personal_rules: str = "hold"
    git_exclude: str = "on"
    credits: str = "pause"


# Inclusive ranges of the integer settings. A value outside its range is ignored (the default
# stands) and logged. `max_workers` and `candidate_cap` are hard ceilings of the design.
RANGES = {
    "max_workers": (1, 2),
    "candidate_cap": (1, MAX_CANDIDATES),
    "hourly_job_budget": (1, 120),
    "model_timeout_s": (30, 3600),
    "upkeep_interval_days": (1, 90),
    "min_user_turns": (0, 20),
    "reclaim_minutes": (1, 24 * 60),
    "unconfirmed_skill_stale_days": (1, 3650),
    "confirmed_skill_stale_days": (1, 3650),
    "rule_stale_days": (1, 3650),
    "max_skills_per_repo": (1, 30),
    "candidates_elsewhere_max": (0, 20),
    "readme_chars": (0, 2000),
    "user_rule_budget": (1, 8000),
    "repo_rule_budget": (1, 8000),
}  # type: Dict[str, Tuple[int, int]]
LIMIT_RANGE = (1, 10_000_000)

# The settings the person chooses, each with its allowed values (the default first) and what
# each value does. Other settings accept typed values through `settings.SETTABLE`.
CHOICES = {
    "shared_edits": ("local", "global"),
    "edits_confirm": ("yes", "no", "propose"),
    "personal_rules": ("hold", "immediate"),
    "git_exclude": ("on", "off"),
    "credits": ("pause", "use"),
}  # type: Dict[str, Tuple[str, ...]]
MEANINGS = {
    "shared_edits": (
        "An edit you make in a learned skill folder, to an item used in other places too: "
        "local = becomes a copy for this repository only; global = changes the shared item "
        "everywhere."),
    "edits_confirm": (
        "What an edit you make in a learned skill folder does: yes = imported, counted as "
        "your confirmation; no = imported, unconfirmed until you review it; propose = held "
        "for you to accept or reject in the review, the folder left as you wrote it."),
    "personal_rules": (
        "When a rule that applies to you everywhere takes effect: hold = after you confirm "
        "it or a second repository shows it; immediate = at once, unconfirmed."),
    "git_exclude": (
        "Whether Claudalyst adds its skill folders to the repository's local git exclude "
        "file: on = yes; off = never, you add the line yourself."),
    "credits": (
        "What learning does once your plan's 5-hour or weekly limit is reached and Claude Code "
        "would bill extra usage (credits): pause = stops after the first call billed to credits "
        "until that limit resets; use = keeps learning on credits and ends a pause."),
}  # type: Dict[str, str]
INITIALIZED = "initialized"  # the `config.json` key `config set` and `init` write


def valid_prefix(prefix: object) -> bool:
    """A skill folder prefix: lower-case letters and digits in hyphen-joined words, ending in a
    hyphen, at most PREFIX_MAX characters."""
    return (isinstance(prefix, str) and len(prefix) <= PREFIX_MAX
            and _PREFIX.match(prefix) is not None)


def _valid(value: Any, default: Any) -> bool:
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, int):
        return isinstance(value, int) and not isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    return False


def _overrides(cls: Any, raw: Mapping[str, Any],
               invalid: Optional[List[str]] = None) -> Dict[str, Any]:
    """The valid, in-range values of raw; the names of the out-of-range ones go to invalid."""
    out = {}  # type: Dict[str, Any]
    for f in fields(cls):
        if f.name not in raw:
            continue
        value = raw[f.name]
        default = getattr(cls(), f.name)
        if f.name == "limits":
            if isinstance(value, dict):
                out[f.name] = Limits(**_overrides(Limits, value, invalid))
        elif f.name == "exclude_globs":
            if isinstance(value, list) and all(isinstance(v, str) for v in value):
                out[f.name] = tuple(value)
        elif _valid(value, default):
            if f.name in CHOICES and value not in CHOICES[f.name]:
                if invalid is not None:
                    invalid.append(f.name)
                continue
            low, high = LIMIT_RANGE if cls is Limits else RANGES.get(f.name, (None, None))
            if (low is None or high is None or isinstance(value, bool)
                    or not isinstance(value, int) or low <= value <= high):
                out[f.name] = value
            elif invalid is not None:
                invalid.append(f.name)
    return out


def load_config(path: Path) -> Config:
    """The configuration at `path` (the store root's config file), defaults for anything absent
    or invalid, and for a file that cannot be read (`read_config`). An invalid `prefix` is
    logged to the store's log beside `path`."""
    cfg = read_config(path)
    return Config() if cfg is None else cfg


def read_config(path: Path, *, strict: bool = False) -> Optional[Config]:
    """Read settings, returning defaults for a missing file and None for an I/O failure.

    A strict read requires an unambiguous JSON object with valid exclusion settings.
    Other readers use defaults when the file cannot be decoded as a JSON object.
    """
    try:
        with open(str(path), encoding="utf-8") as handle:
            raw = (json.load(handle, parse_constant=_reject_constant, object_pairs_hook=_no_duplicates)
                   if strict else json.load(handle))
    except FileNotFoundError:
        return None if strict and path.is_symlink() else Config()
    except OSError:
        return None
    except (ValueError, RecursionError):  # RecursionError: nested past the parser
        return None if strict else Config()
    if not isinstance(raw, dict):
        return None if strict else Config()
    invalid = []  # type: List[str]
    overrides = _overrides(Config, raw, invalid)
    if strict and "exclude_globs" in raw and "exclude_globs" not in overrides:
        return None
    for key in invalid:
        log(store_paths(Path(path).parent), "config-invalid", key=key)
    if "prefix" in raw and not valid_prefix(raw["prefix"]):
        overrides.pop("prefix", None)
        log(store_paths(Path(path).parent), "config-invalid", key="prefix")
    return Config(**overrides)


class ConfigUnreadable(Exception):
    """Wait for the exclusion settings before sending or applying model work."""

    def __init__(self, *, called_model: bool) -> None:
        super().__init__("config-unreadable")
        self.called_model = called_model


def _required_config(path: Path, *, called_model: bool) -> Config:
    cfg = read_config(path, strict=True)
    if cfg is None:
        raise ConfigUnreadable(called_model=called_model)
    return cfg


def disabled(env: Mapping[str, str]) -> bool:
    return env.get("CLAUDALYST_DISABLE", "").strip().lower() not in ("", "0", "false")
