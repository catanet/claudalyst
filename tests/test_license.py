import unittest

from tests import ROOT


class TestLicense(unittest.TestCase):
    def test_license_is_mit_with_copyright_line(self):
        text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("MIT License"))
        self.assertRegex(text, r"(?m)^Copyright \(c\) \d{4}(-\d{4})? \S")
