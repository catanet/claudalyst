"""Entry point: `run.py hook <event>` for hooks, anything else for the command line."""

import io
import os
import sys
from pathlib import Path
from typing import List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _hook(event: str) -> int:
    try:
        from claudalyst.hook import main
        stdin = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
        stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
        main(event, stdin, stdout, os.environ)
        stdout.flush()
    except BaseException:
        pass
    return 0


def run(argv: List[str]) -> int:
    if argv and argv[0] == "hook":
        return _hook(argv[1] if len(argv) > 1 else "")
    # Only a command pulls in the command line module; a hook never does.
    from claudalyst.cli import main
    return main(argv, stderr=sys.stderr)


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
