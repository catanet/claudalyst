"""Install the optional launcher, which resolves the installation at each invocation."""
import os
import shlex
import shutil
import stat
import tempfile
from pathlib import Path

from ..paths import home_from_env
from ..review import Refused

_RESOLVE = """
import json, os, sys
from pathlib import Path
try:
    raw = os.environ.get("CLAUDE_CONFIG_DIR", "")
    if raw and (raw != raw.strip() or not os.path.isabs(raw)):
        raise ValueError("account-unknown")
    root = Path(raw) if raw else Path.home() / ".claude"
    record = json.loads((root / "plugins/installed_plugins.json").read_text(encoding="utf-8"))
    # From any marketplace: this repository's own, or a directory that lists Claudalyst.
    entries = [entry for key, found in record["plugins"].items()
               if key.split("@")[0] == "claudalyst" and isinstance(found, list)
               for entry in found if isinstance(entry, dict)]
    cwd = Path.cwd().resolve()
    choices = []
    for entry in entries:
        scope = entry.get("scope")
        depth = -1
        location = entry.get("installPath")
        if not isinstance(location, str) or not os.path.isabs(location):
            continue
        script = Path(location) / "hooks/launch.sh"
        try:
            if scope in ("project", "local"):
                project = entry.get("projectPath")
                if not isinstance(project, str) or not os.path.isabs(project):
                    continue
                p = Path(project).resolve()
                if p != cwd and p not in cwd.parents:
                    continue
                depth = len(p.parts)
            elif scope not in ("user", "managed"):
                continue
            if not script.is_file():
                continue
        except (OSError, RuntimeError, ValueError):
            continue
        updated = entry.get("lastUpdated")
        rank = (depth, updated if isinstance(updated, str) else "")
        choices.append((rank, str(script)))
    if choices:
        os.execvp("sh", ["sh", max(choices)[1], *sys.argv[1:]])
except (OSError, AttributeError, KeyError, TypeError, ValueError):
    pass
print("Claudalyst is not installed. Install it with /plugin install in Claude Code, or with install.sh.",
      file=sys.stderr)
sys.exit(1)
"""


MARK = "# Claudalyst terminal launcher"
PATH_ADVICE = ('Add the following line to your shell startup file (~/.bashrc, ~/.zshrc or ~/.profile).\n'
               'export PATH="$HOME/.local/bin:$PATH"\n'
               'Open a new terminal or run the export line in this one.')


def path(home: Path) -> Path:
    return home / ".local/bin/claudalyst"


def is_ours(target: Path) -> bool:
    """Check that the current regular file has the launcher marker."""
    try:
        before = target.lstat()
        if not stat.S_ISREG(before.st_mode):
            return False
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(target, flags), encoding="utf-8", errors="replace") as handle:
            if not os.path.samestat(before, os.fstat(handle.fileno())):
                return False
            first = handle.readline(256)
            return first.startswith("#!") and first.endswith("\n") and handle.readline(256).strip() == MARK
    except OSError:
        return False


def remove(home: Path) -> bool:
    target = path(home)
    if not is_ours(target):
        return False
    target.unlink()
    return True


def _write_first(target: Path, script: str) -> None:
    """Install on a filesystem without hard links. Only write a newly created file."""
    try:
        fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise Refused("launcher-exists") from None
    created = os.fstat(fd)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(script)
            handle.flush()
            if os.name != "nt":
                os.fchmod(fd, 0o755)
    except BaseException:
        try:
            if os.path.samestat(created, target.lstat()):
                target.unlink()
        except FileNotFoundError:
            pass
        raise


def install(home: Path, env) -> Path:
    target = path(home)
    folder = target.parent
    folder.mkdir(mode=0o755, exist_ok=True, parents=True)
    script = """#!/bin/sh
""" + MARK + """
check='import sys; sys.exit(sys.version_info < (3, 9))'
for interpreter in python3 python py; do
    flag=
    [ "$interpreter" != py ] || flag=-3
    if "$interpreter" $flag -I -c "$check" >/dev/null 2>&1; then
        exec "$interpreter" $flag -I -c """ + shlex.quote(_RESOLVE) + """ "$@"
    fi
done
echo 'Claudalyst requires Python 3.9 or newer.' >&2
exit 1
"""
    handle = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False)
    temp = Path(handle.name)
    try:
        with handle:
            handle.write(script)
        os.chmod(temp, 0o755)
        if is_ours(target):
            # Refresh checks ownership before replacing the path.
            os.replace(temp, target)
        else:
            try:
                os.link(temp, target)
            except FileExistsError:
                raise Refused("launcher-exists") from None
            except OSError:
                _write_first(target, script)
    finally:
        temp.unlink(missing_ok=True)
    return target


def on_path(env) -> bool:
    home = home_from_env(env)
    found = shutil.which("claudalyst", path=env.get("PATH", ""))
    try:
        return home is not None and found is not None and path(home).samefile(found)
    except OSError:
        return False

