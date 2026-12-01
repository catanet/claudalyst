import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict

from claudalyst import skillfile
from claudalyst.skillfile import UNCONFIRMED_LINE, parse_skill_md, render_skill_md


def parsed_of(text):
    """The parsed skill file, which must parse."""
    parsed = parse_skill_md(text)
    assert parsed is not None
    return parsed


def render(**kw):
    args = dict(name="learned-demo", description="Do the thing", body="## Steps\n\n1. Go.",
                item_id="abc123", version=3, unconfirmed=False)  # type: Dict[str, Any]
    args.update(kw)
    return render_skill_md(**args)


class TestSkillFile(unittest.TestCase):
    def test_round_trip(self):
        parsed = parsed_of(render())
        self.assertEqual(parsed.name, "learned-demo")
        self.assertEqual(parsed.description, "Do the thing")
        self.assertEqual(parsed.body, "## Steps\n\n1. Go.")
        self.assertEqual(parsed.item_id, "abc123")
        self.assertEqual(parsed.version, 3)

    def test_round_trip_crlf(self):
        parsed = parsed_of(render().replace("\n", "\r\n"))
        self.assertEqual(parsed.description, "Do the thing")
        self.assertEqual(parsed.item_id, "abc123")

    def test_description_stays_one_line(self):
        desc = 'Use when: "x" # not a comment\nsecond\r\nthird \\ \u2028 end'
        text = render(description=desc)
        front = text.split("\n---\n", 1)[0]
        lines = [l for l in front.split("\n") if l.startswith("description:")]
        self.assertEqual(len(lines), 1)
        self.assertNotIn("\u2028", front)
        parsed = parsed_of(text)
        self.assertEqual(parsed.description,
                         'Use when: "x" # not a comment second third \\   end')

    def test_description_without_newlines_is_exact(self):
        desc = 'a: b "c" # d \\ \u00e9 \U0001F600'
        self.assertEqual(parsed_of(render(description=desc)).description, desc)

    def test_unconfirmed_line_iff_unconfirmed(self):
        self.assertIn(UNCONFIRMED_LINE, render(unconfirmed=True))
        self.assertNotIn(UNCONFIRMED_LINE, render(unconfirmed=False))
        parsed = parsed_of(render(unconfirmed=True))
        self.assertNotIn(UNCONFIRMED_LINE, parsed.body)
        self.assertEqual(parsed.body, "## Steps\n\n1. Go.")

    def test_file_without_metadata_has_no_id(self):
        parsed = parsed_of('---\nname: mine\ndescription: "hi"\n---\n\nBody\n')
        self.assertIsNone(parsed.item_id)
        self.assertIsNone(parsed.version)
        self.assertEqual(parsed.name, "mine")
        self.assertEqual(parsed.description, "hi")

    def test_plain_unquoted_description(self):
        parsed = parsed_of("---\nname: mine\ndescription: plain words\n---\nBody\n")
        self.assertEqual(parsed.description, "plain words")

    def test_no_frontmatter_is_none(self):
        self.assertIsNone(parse_skill_md("# Just a doc\n"))
        self.assertIsNone(parse_skill_md("---\nname: x\nno closing"))

    def test_content_hash(self):
        self.assertEqual(skillfile.content_hash("a"), skillfile.content_hash("a"))
        self.assertNotEqual(skillfile.content_hash("a"), skillfile.content_hash("b"))
        self.assertEqual(len(skillfile.content_hash("a")), 64)

    def test_write_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "learned-demo"
            skillfile.write_skill_folder(folder, "md", {"refs/a.txt": "A"})
            self.assertEqual((folder / "SKILL.md").read_text(encoding="utf-8"), "md")
            self.assertEqual((folder / "refs" / "a.txt").read_text(encoding="utf-8"), "A")

    def test_escaping_paths_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "learned-demo"
            for bad in ("../x", "a/../../x", str(Path(tmp) / "abs.txt"), "/abs.txt", "C:\\abs.txt"):
                with self.assertRaises(ValueError, msg=bad):
                    skillfile.write_skill_folder(folder, "md", {"ok.txt": "1", bad: "2"})
                self.assertFalse(folder.exists(), bad)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def _refused(self, md, files):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "learned-demo"
            with self.assertRaises(ValueError, msg=repr(files)):
                skillfile.write_skill_folder(folder, md, files)
            self.assertFalse(folder.exists())

    def test_extra_file_cannot_replace_skill_md(self):
        for key in ("SKILL.md", "./SKILL.md", "sub/../SKILL.md", "skill.md", "Skill.MD"):
            self._refused("RENDERED", {key: "OVERRIDE"})
        self._refused("RENDERED", {"ok.txt": "1", "./SKILL.md": "OVERRIDE"})

    def test_duplicate_and_nested_targets_are_refused(self):
        self._refused("md", {"a.txt": "1", "./a.txt": "2"})
        self._refused("md", {"a.txt": "1", "A.TXT": "2"})
        self._refused("md", {"a.txt": "1", "a.txt/b": "2"})
        self._refused("md", {"a/b": "1", "a": "2"})

    def test_symlink_pointing_outside_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside"
            outside.mkdir()
            folder = Path(tmp) / "learned-demo"
            folder.mkdir()
            try:
                (folder / "link").symlink_to(outside, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")
            with self.assertRaises(ValueError):
                skillfile.write_skill_folder(folder, "md", {"link/x.txt": "1"})
            self.assertEqual(list(outside.iterdir()), [])

    def test_unconfirmed_sentence_only_stripped_as_its_own_line(self):
        body = UNCONFIRMED_LINE + " more on the same line"
        self.assertEqual(parsed_of(render(body=body)).body, body)
        self.assertEqual(parsed_of(render(body=body, unconfirmed=True)).body, body)

    def test_body_line_endings_are_canonical(self):
        text = render(body="a\r\nb\rc")
        self.assertNotIn("\r", text)
        self.assertEqual(parsed_of(text).body, "a\nb\nc")

    def test_name_and_id_needing_quotes_round_trip(self):
        for value in ("0123", "1e3", "true", "null", 'a: "b" # c', "x y"):
            parsed = parsed_of(render(name=value, item_id=value))
            self.assertEqual(parsed.name, value)
            self.assertEqual(parsed.item_id, value)


if __name__ == "__main__":
    unittest.main()
