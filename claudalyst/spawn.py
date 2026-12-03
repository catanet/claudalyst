"""Start a background process that outlives the caller and its session."""

import os
import subprocess
from pathlib import Path
from typing import Any, Dict, Mapping, Sequence

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def creation_flags(os_name: str, breakaway: bool = True) -> int:
    """Windows process creation flags for a detached child; 0 elsewhere."""
    if os_name != "nt":
        return 0
    flags = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    if breakaway:
        flags |= CREATE_BREAKAWAY_FROM_JOB
    return flags


def spawn_detached(argv: Sequence[str], env: Mapping[str, str], cwd: Path,
                   log_path: Path) -> int:
    """Start argv detached, with stdin, stdout and stderr on the null device.

    The child reports through the structured log, which scrubs what it writes; its raw
    interpreter output (a crash trace naming plugin paths) is not kept, so `log_path` is
    unused. Returns the child's pid without waiting for it: a caller that lives on collects
    the child by that pid.
    """
    del log_path
    kwargs = dict(args=list(argv), env=dict(env), cwd=str(cwd),
                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                  stderr=subprocess.DEVNULL, close_fds=True)  # type: Dict[str, Any]
    if os.name == "nt":
        try:
            proc = subprocess.Popen(creationflags=creation_flags("nt"), **kwargs)
        except OSError:
            # The job forbids breakaway: start detached without it.
            proc = subprocess.Popen(
                creationflags=creation_flags("nt", breakaway=False), **kwargs)
    else:
        proc = subprocess.Popen(start_new_session=True, **kwargs)
    pid = proc.pid
    # The handle never waits for the child; mark it reaped so discarding it does not warn.
    proc.returncode = 0
    return pid
