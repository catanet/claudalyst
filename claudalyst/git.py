"""Read-only git access. Only the exact argument lists in READ_COMMANDS run."""

import os
import subprocess
from typing import Dict, Optional

READ_COMMANDS = {
    ("rev-parse", "--show-toplevel"),
    ("rev-parse", "--git-common-dir"),
    ("remote", "get-url", "origin"),
    ("rev-list", "--max-parents=0", "HEAD"),
}

# The listed commands whose output is a path: only git's line terminator is removed from it.
PATH_COMMANDS = {
    ("rev-parse", "--show-toplevel"),
    ("rev-parse", "--git-common-dir"),
}

# Placed before the subcommand on every call; never taken from the caller.
FIXED_OPTIONS = ("-c", "core.fsmonitor=false", "-c", "protocol.allow=never")


class GitWriteRefused(Exception):
    """Raised for any git invocation that is not an exact listed read command."""


def _clean_env() -> Dict[str, str]:
    """The caller's environment without inherited GIT_* variables, prompts, lazy fetches and every transport off."""
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1",
               GIT_ALLOW_PROTOCOL="none")
    return env


def run_git(cwd: str, *args: str, timeout: float = 5.0) -> Optional[str]:
    """Run a listed read command in cwd; its stdout, or None on any failure. The output of a
    command that returns a path loses only its final line terminator, so a name that ends in
    a space keeps it; any other output is stripped."""
    if tuple(args) not in READ_COMMANDS:
        raise GitWriteRefused("git %s is not a listed read command" % (" ".join(args[:2]),))
    try:
        proc = subprocess.run(["git"] + list(FIXED_OPTIONS) + list(args), cwd=cwd,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=_clean_env(), timeout=timeout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if proc.returncode != 0:
        return None
    out = os.fsdecode(proc.stdout)
    if tuple(args) not in PATH_COMMANDS:
        return out.strip()
    if out.endswith("\n"):
        out = out[:-1]
        if os.name == "nt" and out.endswith("\r"):
            out = out[:-1]
    return out
