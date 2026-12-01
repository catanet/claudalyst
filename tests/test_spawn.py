import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from claudalyst import spawn
from tests.helpers import ROOT, temp_env

PARENT = """
import sys
from pathlib import Path
from claudalyst.spawn import spawn_detached
out = Path(sys.argv[1])
child = ("import os, sys, time; end = time.monotonic() + 30\\n"
         "while not os.path.exists(sys.argv[2]) and time.monotonic() < end: time.sleep(0.01)\\n"
         "open(sys.argv[1], 'w').write(str(os.getsid(0) if os.name != 'nt' else 0))")
spawn_detached([sys.executable, "-c", child, str(out / "child.txt"), str(out / "release")],
               dict(__import__('os').environ), out, out / "child.log")
"""


def wait_for(path: Path, deadline_s: float = 5.0) -> bool:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        if path.exists() and path.read_text(encoding="utf-8").strip():
            return True
        time.sleep(0.02)
    return False


class TestSpawn(unittest.TestCase):
    def reap(self, pid: int) -> None:
        """Stop and reap a direct child that spawn_detached never waits for."""
        if os.name == "nt":
            return
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass

    def test_child_outlives_parent(self):
        with temp_env() as te:
            env = dict(te.env, PYTHONPATH=str(ROOT))
            out = te.home
            rc = subprocess.run([sys.executable, "-c", PARENT, str(out)], env=env,
                                cwd=str(out), timeout=30).returncode
            self.assertEqual(rc, 0)
            self.assertFalse((out / "child.txt").exists())  # it waits for the release
            (out / "release").write_text("go", encoding="utf-8")  # the parent has exited
            self.assertTrue(wait_for(out / "child.txt"))
            if os.name != "nt":
                sid = (out / "child.txt").read_text(encoding="utf-8")
                self.assertNotEqual(int(sid), os.getsid(0))

    def test_spawn_returns_quickly(self):
        with temp_env() as te:
            pid = spawn.spawn_detached([sys.executable, "-c", "import time; time.sleep(2)"],
                                       te.env, te.home, te.home / "c.log")
            self.addCleanup(self.reap, pid)
            self.assertIsInstance(pid, int)
            self.assertGreater(pid, 0)
            if os.name != "nt":
                os.kill(pid, 0)

    def test_child_stdin_is_closed(self):
        with temp_env() as te:
            out = te.home / "stdin.txt"
            code = ("import sys; d = sys.stdin.read(); "
                    "open(sys.argv[1], 'w').write('eof:' + repr(d))")
            pid = spawn.spawn_detached([sys.executable, "-c", code, str(out)], te.env, te.home,
                                       te.home / "c.log")
            self.addCleanup(self.reap, pid)
            self.assertTrue(wait_for(out))
            self.assertEqual(out.read_text(encoding="utf-8"), "eof:''")

    def test_child_streams_are_the_null_device(self):
        with mock.patch.object(spawn.subprocess, "Popen") as popen:
            popen.return_value.pid = 4321
            self.assertEqual(spawn.spawn_detached(["x"], {}, Path("."), Path("c.log")), 4321)
        kwargs = popen.call_args.kwargs
        for stream in ("stdin", "stdout", "stderr"):
            self.assertIs(kwargs[stream], subprocess.DEVNULL, stream)

    def test_windows_flags(self):
        self.assertTrue(spawn.creation_flags("nt") & 0x01000000)
        self.assertFalse(spawn.creation_flags("nt", breakaway=False) & 0x01000000)
        self.assertTrue(spawn.creation_flags("nt", breakaway=False) & 0x00000008)
        self.assertTrue(spawn.creation_flags("nt") & 0x00000200)
        self.assertEqual(spawn.creation_flags("posix"), 0)


if __name__ == "__main__":
    unittest.main()
