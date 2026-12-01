import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

from claudalyst import spawn
from tests.helpers import ROOT, temp_env

PARENT = """
import sys, time
from pathlib import Path
from claudalyst.spawn import spawn_detached
out = Path(sys.argv[1])
child = ("import os, sys, time; time.sleep(0.3); "
         "open(sys.argv[1], 'w').write('%d %f' % (os.getsid(0) if os.name != 'nt' else 0, time.time()))")
spawn_detached([sys.executable, "-c", child, str(out / "child.txt")], dict(__import__('os').environ),
               out, out / "child.log")
(out / "parent.txt").write_text(repr(time.time()))
"""


def wait_for(path: Path, deadline_s: float = 5.0) -> bool:
    end = time.monotonic() + deadline_s
    while time.monotonic() < end:
        if path.exists() and path.read_text(encoding="utf-8").strip():
            return True
        time.sleep(0.02)
    return False


class TestSpawn(unittest.TestCase):
    def test_child_outlives_parent(self):
        with temp_env() as te:
            env = dict(te.env, PYTHONPATH=str(ROOT))
            out = te.home
            rc = subprocess.run([sys.executable, "-c", PARENT, str(out)], env=env,
                                cwd=str(out), timeout=30).returncode
            parent_end = time.time()
            self.assertEqual(rc, 0)
            self.assertFalse((out / "child.txt").exists())
            self.assertTrue(wait_for(out / "child.txt"))
            sid, written = (out / "child.txt").read_text(encoding="utf-8").split()
            self.assertGreater(float(written), float((out / "parent.txt").read_text(encoding="utf-8")))
            self.assertLess(parent_end, float(written))
            if os.name != "nt":
                self.assertNotEqual(int(sid), os.getsid(0))

    def test_spawn_returns_quickly(self):
        with temp_env() as te:
            pid = spawn.spawn_detached([sys.executable, "-c", "import time; time.sleep(2)"],
                                       te.env, te.home, te.home / "c.log")
            self.assertIsInstance(pid, int)
            self.assertGreater(pid, 0)
            if os.name != "nt":
                os.kill(pid, 0)
                os.kill(pid, 15)

    def test_child_stdin_is_closed(self):
        with temp_env() as te:
            out = te.home / "stdin.txt"
            code = ("import sys; d = sys.stdin.read(); "
                    "open(sys.argv[1], 'w').write('eof:' + repr(d))")
            spawn.spawn_detached([sys.executable, "-c", code, str(out)], te.env, te.home,
                                 te.home / "c.log")
            self.assertTrue(wait_for(out))
            self.assertEqual(out.read_text(encoding="utf-8"), "eof:''")

    def test_child_output_is_discarded(self):
        with temp_env() as te:
            done = te.home / "done.txt"
            log_path = te.home / "c.log"
            code = ("import sys; print('out'); print('err', file=sys.stderr); "
                    "open(sys.argv[1], 'w').write('x')")
            spawn.spawn_detached([sys.executable, "-c", code, str(done)], te.env, te.home,
                                 log_path)
            self.assertTrue(wait_for(done))
            self.assertFalse(log_path.exists() and log_path.read_bytes())

    def test_windows_flags(self):
        self.assertTrue(spawn.creation_flags("nt") & 0x01000000)
        self.assertFalse(spawn.creation_flags("nt", breakaway=False) & 0x01000000)
        self.assertTrue(spawn.creation_flags("nt", breakaway=False) & 0x00000008)
        self.assertTrue(spawn.creation_flags("nt") & 0x00000200)
        self.assertEqual(spawn.creation_flags("posix"), 0)


if __name__ == "__main__":
    unittest.main()
