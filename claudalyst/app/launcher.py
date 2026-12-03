"""Install the optional launcher, which resolves the installation at each invocation."""
import os
import shlex
import shutil
import stat
import tempfile
from pathlib import Path

from ..explain import REASONS
from ..paths import home_from_env
from ..review import Refused

NOT_RESTORED = ("The update may have put back an older terminal command, which does not know "
                "--dir. First make ~/.local/bin/claudalyst readable and its folder writable "
                "again, or move the file aside if you cannot tell it is yours. Then write the "
                "current one again from a Claude Code folder on 0.3.0 or later: "
                "sh <its plugin folder>/hooks/launch.sh launcher, or, once the command runs, "
                "CLAUDE_CONFIG_DIR=<its absolute path> claudalyst launcher.")
_RESOLVE = """
import json, os, stat, sys
from pathlib import Path


def read_own(target):
    # The launcher's text, read only from a regular file: a link is not followed and a FIFO is
    # never waited on (both read as empty, as does a missing file), and a file past the bound
    # is not read at all. None when a regular file is there but cannot be read now.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(target, flags)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return ""
            data = handle.read(65537)
    except OSError:
        try:
            return None if stat.S_ISREG(os.lstat(target).st_mode) else ""
        except FileNotFoundError:
            return ""
        except OSError:
            return None
    return "" if len(data) > 65536 else data.decode("utf-8", "replace")


def find_home():
    # As paths.home_from_env: an absolute HOME, else the one the system records; never a
    # relative one, which would read an install record from the working folder.
    for key in ("HOME", "USERPROFILE"):
        value = os.environ.get(key)
        if value and os.path.isabs(value):
            return value
    try:
        import pwd
        found = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError, OSError):
        return ""
    return found if found and os.path.isabs(found) else ""


home = find_home()
args = sys.argv[1:]
named = None
if args[:1] == ["--dir"]:
    if len(args) < 2:
        print("Name a Claude Code folder after --dir, for example --dir claude-work.", file=sys.stderr)
        sys.exit(2)
    named, args = args[1], args[2:]
elif args and args[0].startswith("--dir="):
    named, args = args[0][len("--dir="):], args[1:]
if named is not None and args and (args[0] == "--dir" or args[0].startswith("--dir=")):
    print("Choose one Claude Code folder with --dir.", file=sys.stderr)
    sys.exit(2)
if named is not None:
    # The folder --dir names, by the command line's rule (accounts.named_config_dir). It is
    # applied here and not passed on, so an account still on an older version runs as well.
    folder = named
    if named == "~" or named.startswith("~/"):
        folder = home + named[1:] if home else ""
    elif named and "/" not in named and named not in (".", ".."):
        folder = os.path.join(home, named if named.startswith(".") else "." + named) if home else ""
    if not folder or ".." in named.split("/") or not os.path.isdir(folder):
        print("claudalyst: config-dir-missing")
        if sys.stdout.isatty():
            print("  " + MISSING)
        sys.exit(1)
    os.environ["CLAUDE_CONFIG_DIR"] = os.path.normpath(os.path.abspath(folder))
try:
    raw = os.environ.get("CLAUDE_CONFIG_DIR", "")
    if raw and (raw != raw.strip() or not os.path.isabs(raw)):
        raise ValueError("account-unknown")
    if not raw and not home:
        raise ValueError("home-unknown")
    root = Path(raw) if raw else Path(home) / ".claude"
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
        script = max(choices)[1]
        if args[:1] == ["update"] and home:
            # An older install's update rewrites this shared launcher with its own copy, which
            # knows no --dir: put this one back afterward.
            own = os.path.join(home, ".local/bin/claudalyst")
            mine = read_own(own) or ""
            import subprocess, tempfile
            code = subprocess.call(["sh", script, *args])
            after = read_own(own)
            if "--dir" in mine and after is None:
                # A regular launcher that cannot be read now: whether it still knows --dir
                # cannot be checked, so the update is not reported as a plain success.
                print("claudalyst: launcher-not-restored", file=sys.stderr)
                print("  " + NOT_RESTORED, file=sys.stderr)
                code = code or 1
            elif ("--dir" in mine and "--dir" not in after and not os.path.islink(own)
                    and after.splitlines()[:2] == mine.splitlines()[:2]):
                try:
                    # Created new under a name no one can plant, and given its mode only
                    # through its own descriptor.
                    fd, temp = tempfile.mkstemp(prefix=".claudalyst-", suffix=".tmp",
                                                dir=os.path.dirname(own))
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8") as handle:
                            handle.write(mine)
                            handle.flush()
                            if hasattr(os, "fchmod"):
                                os.fchmod(fd, 0o755)
                            else:
                                os.chmod(temp, 0o755)
                        os.replace(temp, own)
                    except BaseException:
                        try:
                            os.unlink(temp)
                        except OSError:
                            pass
                        raise
                except OSError:
                    print("claudalyst: launcher-not-restored", file=sys.stderr)
                    print("  " + NOT_RESTORED, file=sys.stderr)
                    code = code or 1
            sys.exit(code)
        os.execvp("sh", ["sh", script, *args])
except (OSError, AttributeError, KeyError, TypeError, ValueError):
    pass
print("Claudalyst is not installed. Install it with /plugin install in Claude Code, or with install.sh.",
      file=sys.stderr)
sys.exit(1)
""".replace("NOT_RESTORED", repr(NOT_RESTORED)).replace("MISSING", repr(REASONS["config-dir-missing"]))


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

