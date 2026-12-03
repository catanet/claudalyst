"""Tests for the README recorder's terminal: the alternate-screen switches. The recorder is a
maintainer script, so it is loaded by path, with a stand-in for its `pyte` screen library."""

import os
import sys
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "capture_app.py"


def load_recorder() -> ModuleType:
    name = "capture_app_under_test"
    module = ModuleType(name)
    module.__file__ = str(SCRIPT)
    with mock.patch.dict(sys.modules, {"pyte": ModuleType("pyte")}):
        SourceFileLoader(name, str(SCRIPT)).exec_module(module)
    return module


class FakeScreen:
    """Row 0 of the buffer maps the order of each written part to its bytes."""

    def __init__(self, rows: int):
        self.buffer = [{} for _ in range(rows)]
        self.cursor = SimpleNamespace(x=0, y=0)

    def reset(self) -> None:
        for row in self.buffer:
            row.clear()

    def cursor_position(self, line: int, column: int) -> None:
        self.cursor.y, self.cursor.x = line - 1, column - 1

    def written(self) -> bytes:
        return b"".join(text for _, text in sorted(self.buffer[0].items()))


class FakeStream:
    def __init__(self, screen: FakeScreen):
        self.screen = screen
        self.fed = b""

    def feed(self, part: bytes) -> None:
        self.fed += part
        row = self.screen.buffer[0]
        row[len(row)] = part


@unittest.skipIf(os.name == "nt", "the recorder needs a POSIX terminal (fcntl, pty, termios)")
class FeedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.recorder = load_recorder()

    def terminal(self):
        term = self.recorder.Terminal.__new__(self.recorder.Terminal)
        term.screen = FakeScreen(self.recorder.ROWS)
        term.stream = FakeStream(term.screen)
        term.saved = None
        term.held = b""
        return term

    def tour(self, cut):
        """A shell line, an app on the alternate screen, a line after it; cut into two reads at
        `cut`, or kept whole when it is None."""
        data = b"shell" + self.recorder.ALT_ON + b"app" + self.recorder.ALT_OFF + b"later"
        term = self.terminal()
        for read in ([data] if cut is None else [data[:cut], data[cut:]]):
            term.feed(read)
        return term

    def test_a_switch_split_across_two_reads_is_handled_like_an_intact_one(self):
        intact = self.tour(None)
        self.assertEqual(intact.screen.written(), b"shelllater")  # the app's screen is gone
        self.assertIsNone(intact.saved)
        total = len(b"shell" + self.recorder.ALT_ON + b"app" + self.recorder.ALT_OFF + b"later")
        for cut in range(1, total):
            with self.subTest(cut=cut):
                split = self.tour(cut)
                self.assertEqual(split.screen.written(), intact.screen.written())
                self.assertEqual((split.saved, split.held), (None, b""))

    def test_an_escape_sequence_that_is_not_a_switch_reaches_the_screen_whole(self):
        term = self.terminal()
        term.feed(b"a\x1b[?10")
        term.feed(b"25hb")
        self.assertEqual(term.stream.fed, b"a\x1b[?1025hb")


if __name__ == "__main__":
    unittest.main()
