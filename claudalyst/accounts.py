"""Account resolution and the worker environment."""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Mapping, Optional

DEFAULT = "default"


@dataclass(frozen=True)
class Account:
    key: str
    worker_config_dir: Optional[str]
    skip_reason: Optional[str]


_SCRUB_ON = ("1", "true", "yes", "on")
_UNKNOWN = "account-unknown"


def _normalize(path: str) -> str:
    """Absolute, normalized, never resolved through links."""
    out = os.path.normpath(os.path.abspath(path))
    if os.name != "nt":
        out = "/" + out.lstrip("/")
    return out


def _scrubbed(env: Mapping[str, str]) -> bool:
    return env.get("CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", "").strip().lower() in _SCRUB_ON


def _same(a: str, b: str) -> bool:
    return os.path.normcase(a) == os.path.normcase(b)


def _default_root(home: Path) -> str:
    return _normalize(str(Path(home) / ".claude"))


def _key_for_root(root: str, home: Path) -> str:
    return DEFAULT if _same(root, _default_root(home)) else root


def named_config_dir(value: str, home: Path) -> Optional[str]:
    """The configuration folder `--dir` names, or None when it is not an existing folder. A
    bare name is a folder in the home folder, with or without its leading dot: `claude-work` and
    `.claude-work` both name `~/.claude-work`. A value with a slash, `.` or a leading `~/` is a
    path. A path with a `..` part is refused: after a link it names another folder than its
    spelling does. The launcher applies the same rule before it reads the folder's install
    record."""
    if ".." in value.split("/"):
        return None
    if value == "~" or value.startswith("~/"):
        value = str(home) + value[1:]
    elif value and "/" not in value and value not in (".", ".."):
        value = str(Path(home) / (value if value.startswith(".") else "." + value))
    if not value:
        return None
    folder = _normalize(value)
    return folder if os.path.isdir(folder) else None


def config_root_from_transcript(transcript_path: str) -> Optional[str]:
    """The folder above projects/<slug>/<file>.jsonl, or None."""
    if not transcript_path or not os.path.isabs(transcript_path):
        return None
    path = _normalize(transcript_path)
    projects_dir = os.path.dirname(os.path.dirname(path))
    if os.path.basename(projects_dir) != "projects":
        return None
    root = os.path.dirname(projects_dir)
    if root == os.path.dirname(root):
        return None
    return root


def config_root_for(key: str, home: Path) -> Path:
    if key == DEFAULT:
        return Path(home) / ".claude"
    return Path(key)


def from_transcript(env: Mapping[str, str]) -> bool:
    """True when the environment does not name the account: the configuration variable is
    absent (or empty) and the session is not scrubbed. A hook then takes the account from the
    root its session's transcript sits under; a command line, which has no transcript path,
    runs the default configuration (`shell_account`)."""
    return not env.get("CLAUDE_CONFIG_DIR", "") and not _scrubbed(env)


def resolve_account(env: Mapping[str, str], transcript_path: Optional[str],
                    home: Path) -> Account:
    """The session's account. A set `CLAUDE_CONFIG_DIR` decides alone and the transcript is
    not consulted; a malformed value (whitespace-only, padded or relative) is an
    `account-unknown` skip. An absent or empty variable counts as not set: it falls back to the
    transcript, and with no usable transcript root that is the default account, not a skip.
    Without it, the root the transcript sits under decides, and no usable root is the default
    account; a scrubbed session with no usable root is an `account-unknown` skip, never a
    guess. An account the transcript's root names, other than the default one, gives the
    worker that root as its configuration folder, so its model calls bill the login the
    account is keyed by, whether or not the session was scrubbed."""
    unknown = Account(DEFAULT, None, _UNKNOWN)
    raw = env.get("CLAUDE_CONFIG_DIR", "")
    if raw:
        configured = raw.strip()
        if not configured or configured != raw or not os.path.isabs(configured):
            return unknown
        return Account(_key_for_root(_normalize(configured), home), None, None)
    root = config_root_from_transcript(transcript_path or "")
    if root is None:
        return unknown if _scrubbed(env) else Account(DEFAULT, None, None)
    key = _key_for_root(root, home)
    return Account(key, None if key == DEFAULT else root, None)


def shell_account(env: Mapping[str, str], home: Path) -> Optional[Account]:
    """The account of a command run from this shell, from its own environment alone: the
    variable decides when set (a bad value is an `account-unknown` skip); absent and not
    scrubbed is the default account; scrubbed without the variable is None, because the
    shell cannot tell and only a recorded session can."""
    if from_transcript(env):
        return Account(DEFAULT, None, None)
    if not env.get("CLAUDE_CONFIG_DIR", ""):
        return None
    return resolve_account(env, None, home)


def worker_env(env: Mapping[str, str], account: Account,
               store_root: Optional[Path] = None) -> Dict[str, str]:
    """A copy of env marked as a worker; the configuration folder only when needed. With
    `store_root`, the child is told that exact folder, so it never resolves another."""
    out = dict(env)
    out["CLAUDALYST_WORKER"] = "1"
    if store_root is not None:
        out["CLAUDALYST_HOME"] = str(store_root)
    if account.worker_config_dir:
        out["CLAUDE_CONFIG_DIR"] = account.worker_config_dir
    return out
