"""Shared test helpers."""

import atexit
import importlib
import itertools
import json
import os
import pkgutil
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, Iterator, List, Optional, Tuple, Type, TypeVar
from unittest import mock

from claudalyst.paths import StorePaths, ensure_dirs, store_paths

T = TypeVar("T")

ROOT = Path(__file__).resolve().parent.parent

# The only ambient variables a test environment inherits; every Claude, Claudalyst and
# store-location variable, and the import path, is left out, so a test never depends on the
# shell it runs in. A child that needs the import path sets PYTHONPATH itself.
_ALLOWED = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT",
            "COMSPEC", "PATHEXT", "PYTHONIOENCODING", "PYTHONUTF8", "TZ")


def typed(value: object, cls: Type[T]) -> T:
    """value, checked to be an instance of cls and typed as one."""
    assert isinstance(value, cls), "%r is not a %s" % (value, cls.__name__)
    return value


_dir_counter = itertools.count(1)
_SYLLABLES = ["%s%s" % (c, v) for c in "bdfgklmnprstvz" for v in "aeiou"]


def _word(number: int) -> str:
    """number as pronounceable lowercase syllables, at least two, so the name reads as words."""
    syllables = []
    while number or len(syllables) < 2:
        number, digit = divmod(number, len(_SYLLABLES))
        syllables.append(_SYLLABLES[digit])
    return "".join(syllables)


def make_dir(prefix: str = "claudalyst-", parent: Optional[object] = None) -> Path:
    """A new private folder named prefix, the process id and a counter, and nothing random.

    A random temporary name can read as a secret to Claudalyst's own scrub (two random names
    nested in one path often do, and so does one next to a random checkout name), so a test
    that compares scrubbed paths would fail now and then. These names are fixed words and
    pronounceable syllables, which the scrub reads as plain words and never redacts.
    """
    base = str(parent) if parent is not None else tempfile.gettempdir()
    while True:
        path = os.path.join(base, "%s%s-%s" % (prefix, _word(os.getpid()), _word(next(_dir_counter))))
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            continue
        return Path(path)


class TempDir:
    """Stand-in for tempfile.TemporaryDirectory with a name from make_dir."""

    def __init__(self, prefix: str = "claudalyst-", dir: Optional[object] = None) -> None:
        self.name = str(make_dir(prefix, dir))

    def cleanup(self) -> None:
        shutil.rmtree(self.name, ignore_errors=True)

    def __enter__(self) -> str:
        return self.name

    def __exit__(self, *exc: object) -> None:
        self.cleanup()


_template_db = None  # type: Optional[Path]


def _migrated_template() -> Path:
    """A migrated, closed database file, built once per process and only ever copied."""
    global _template_db
    if _template_db is None:
        from claudalyst import db
        folder = make_dir("claudalyst-template-").resolve()
        atexit.register(shutil.rmtree, str(folder), True)
        template = folder / "template.db"
        connection = db.connect(template)
        try:
            db.migrate(connection)
        finally:
            connection.close()
        _template_db = template
    return _template_db


@dataclass
class TestEnv:
    __test__ = False  # not a test case, despite the name

    home: Path
    paths: StorePaths
    env: Dict[str, str]

    def conn(self, busy_timeout: float = 10.0):
        """A migrated connection to this store's database; the caller closes it."""
        from claudalyst import db
        if not self.paths.db.exists():
            shutil.copyfile(str(_migrated_template()), str(self.paths.db))
        connection = db.connect(self.paths.db, busy_timeout)
        db.migrate(connection)
        return connection


@contextmanager
def temp_env() -> Iterator[TestEnv]:
    """A temporary home and store, applied to os.environ and removed on exit."""
    tmp = make_dir("claudalyst-test-").resolve()
    try:
        home = tmp / "home"
        home.mkdir()
        paths = store_paths(home / "store")
        ensure_dirs(paths)
        env = {k: v for k, v in os.environ.items() if k in _ALLOWED}
        env["PATH"] = os.pathsep.join(
            [str(STUB)] + [p for p in env.get("PATH", "").split(os.pathsep) if p])
        env.update(HOME=str(home), USERPROFILE=str(home),
                   CLAUDALYST_HOME=str(paths.root))
        with mock.patch.dict(os.environ, env, clear=True):
            yield TestEnv(home=home, paths=paths, env=dict(env))
    finally:
        shutil.rmtree(str(tmp), ignore_errors=True)


def run_launcher(args: List[str], stdin: str, env: Dict[str, str],
                 root: Path = ROOT, cwd: Optional[Path] = None) -> subprocess.CompletedProcess:
    """Run hooks/launch.sh under /bin/sh with the given environment and stdin."""
    return subprocess.run(
        ["/bin/sh", str(Path(root) / "hooks" / "launch.sh")] + list(args),
        input=stdin.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, cwd=str(cwd) if cwd else None, timeout=60)


STUB = ROOT / "tests" / "fixtures" / "bin"


def stub_env(base: Dict[str, str], mode: str,
             answers: Optional[list] = None) -> Tuple[Dict[str, str], Path]:
    """base plus a sealed PATH and the stub's log path.

    PATH is the stub folder, then a folder holding only a `python3` link for the
    stub's shebang, so no other `claude` can be reached. The folder and the log live
    under base["HOME"], which the caller owns and removes.
    """
    home = base.get("HOME")
    if not home or not Path(home).is_dir():
        raise ValueError("stub_env needs base['HOME'] to be an existing folder")
    shim = Path(home) / "stub-path"
    shim.mkdir(exist_ok=True)
    link = shim / "python3"
    if not link.exists():
        try:
            link.symlink_to(sys.executable)
        except OSError:
            pass
    env = dict(base)
    env["PATH"] = str(STUB) + os.pathsep + str(shim)
    env["CLAUDALYST_STUB_MODE"] = mode
    env["CLAUDALYST_STUB_ANSWERS"] = json.dumps(answers or [])
    log = Path(home) / "stub.log"
    env["CLAUDALYST_STUB_LOG"] = str(log)
    return env, log


class ScriptedRunner:
    """An in-process ModelRunner that returns scripted answers in order.

    An answer that is an exception instance is raised instead of returned.
    """

    def __init__(self, answers: list) -> None:
        self.answers = list(answers)
        self.calls = []  # type: List[dict]

    def run(self, prompt: str, *, model: str, effort: str, schema: dict,
            timeout: float) -> dict:
        self.calls.append({"prompt": prompt, "model": model, "effort": effort,
                           "schema": schema, "timeout": timeout})
        if not self.answers:
            raise AssertionError("ScriptedRunner has no answer left")
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def fake_repo(path: Path, remote: Optional[str] = None,
              worktree: Optional[Path] = None) -> Path:
    """A minimal repository laid out as plain files (no git write is run). `worktree` sets
    `core.worktree`, which moves the repository's top folder there."""
    path = Path(path)
    git_dir = path / ".git"
    (git_dir / "objects").mkdir(parents=True)
    (git_dir / "refs" / "heads").mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    config = "[core]\n\trepositoryformatversion = 0\n"
    if worktree is not None:
        config += "\tworktree = %s\n" % worktree
    if remote:
        config += '[remote "origin"]\n\turl = %s\n' % remote
    (git_dir / "config").write_text(config, encoding="utf-8")
    return path


def fake_worktree(main: Path, path: Path) -> Path:
    """A linked work tree of a fake_repo, laid out as plain files."""
    main, path = Path(main), Path(path)
    admin = main / ".git" / "worktrees" / path.name
    admin.mkdir(parents=True)
    path.mkdir(parents=True, exist_ok=True)
    (admin / "HEAD").write_text("ref: refs/heads/" + path.name + "\n", encoding="utf-8")
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    (admin / "gitdir").write_text(str(path / ".git") + "\n", encoding="utf-8")
    (path / ".git").write_text("gitdir: " + str(admin) + "\n", encoding="utf-8")
    return path


def patch_shared(package: ModuleType, name: str, new: Any = mock.DEFAULT,
                 **kwargs: Any) -> "SharedPatch":
    """Replaces `name` in every module of `package` that holds it, as one `mock.patch.object`.

    A package split from one module imports shared names from one part into another, so a test
    that replaced a name in the module replaces it in each part that looks it up. Works as a
    context manager (yielding the replacement) or with `start` and `stop`.
    """
    return SharedPatch(package, name, new, **kwargs)


class SharedPatch:
    """The patches `patch_shared` starts and stops together."""

    def __init__(self, package: ModuleType, name: str, new: Any = mock.DEFAULT,
                 **kwargs: Any) -> None:
        self.package, self.name, self.new, self.kwargs = package, name, new, kwargs
        self.patchers = []  # type: List[Any]

    def start(self) -> Any:
        parts = [self.package] + [
            importlib.import_module("%s.%s" % (self.package.__name__, info.name))
            for info in pkgutil.iter_modules(self.package.__path__)]
        holders = [part for part in parts if self.name in vars(part)]
        if not holders:
            raise AttributeError("%s holds no %s" % (self.package.__name__, self.name))
        original = vars(holders[0])[self.name]
        value = mock.MagicMock(**self.kwargs) if self.new is mock.DEFAULT else self.new
        try:
            for part in holders:
                if vars(part)[self.name] is original:
                    patcher = mock.patch.object(part, self.name, value)
                    patcher.start()
                    self.patchers.append(patcher)
        except BaseException:
            self.stop()  # a start that fails leaves no part patched
            raise
        return value

    def stop(self) -> None:
        while self.patchers:
            self.patchers.pop().stop()

    def __enter__(self) -> Any:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()
