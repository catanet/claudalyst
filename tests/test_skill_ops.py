import sqlite3
import unittest
from typing import Any, Dict, List, cast

from claudalyst import apply, items, skillfile
from claudalyst.apply import ApplyContext
from claudalyst.operations import Candidate, CreateSkill, PatchSkill, Skip, TriggerTests
from claudalyst.validate import OpContext, check_operation
from tests.helpers import temp_env

HOME = "/home/someone"
BODY = ("## When to use\nWhen a package is ready to be published.\n\n"
        "## Steps\n1. Build from a clean checkout, because stale output hides errors.\n"
        "2. Publish with the release tag, because the tag names the files.\n\n"
        "## Pitfalls\nNever publish from a dirty tree, because the files then differ from the tag.\n\n"
        "## Verification\nInstall the published package in an empty folder and import it.")
DESCRIPTION = "Use when publishing a package to its registry"
NAME = "release-a-package"
SHOULD = ["publish the library", "cut a release of this package", "push the new version out"]
SHOULD_NOT = ["fix the failing test", "rename a variable", "write the changelog entry"]
ATTACKS = ["../x", "/x", "C:\\x", "a\\b", "a//b", "./a", "SKILL.md", "skill.MD", "a\x00b",
           "/".join(["d"] * 20), "a/../b", "a/./b", "", ".hidden", "a/", "a:b", "nul.txt", "x.",
           "a\nb", "ä.md",
           "SKILL.md/x", "skill.md/x", "x" * 300, "CON", "a.md ", "C:x"]


def got(conn: sqlite3.Connection, item_id: str) -> items.Item:
    item = items.get(conn, item_id)
    assert item is not None, item_id
    return item


def create(**kw) -> CreateSkill:
    base = dict(candidate=0, name=NAME, title="Package publication", description=DESCRIPTION, body=BODY, about="repo",
                trigger_tests=TriggerTests(should=list(SHOULD), should_not=list(SHOULD_NOT)),
                files={})  # type: Dict[str, Any]
    base.update(kw)
    return CreateSkill(**base)


def patch(item_id: str, **kw) -> PatchSkill:
    base = dict(candidate=0, id=item_id, old="Build from a clean checkout", new="Build from a fresh clone",
                effect="contradicts", file=None)  # type: Dict[str, Any]
    base.update(kw)
    return PatchSkill(**base)


def skill_item(**kw) -> items.Item:
    base = dict(id=items.new_id("skill"), kind="skill", status="confirmed", user_scope=False,
                repos=["repo-a"], requirements=[], origin_repo="repo-a", name="deploy-a-site",
                description="Use when deploying the site", body=BODY,
                files={"scripts/run.sh": "echo run\n"})  # type: Dict[str, Any]
    base.update(kw)
    return items.Item(**base)


class SkillCase(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)

    def put(self, **kw) -> items.Item:
        item = skill_item(**kw)
        items.put(self.conn, item)
        return item

    def ctx(self, **kw) -> OpContext:
        scope = {i.id: i for i in items.in_scope(self.conn, "repo-a")}
        base = dict(conn=self.conn, repo_id="repo-a", tags=["tool:npm"], env_tag="env:linux",
                    in_scope=scope, offered=set(), loaded_learned=set(), home=HOME,
                    prefix="learned-", max_skills=30)  # type: Dict[str, Any]
        base.update(kw)
        return OpContext(**base)

    def verdict(self, op, **kw):
        v = check_operation(op, self.ctx(**kw))
        return v.ok, v.reason, v.form


class CreateChecksTest(SkillCase):
    def test_title_must_name_the_new_skill(self):
        for title in ("", " ", "Use when publishing"):
            with self.subTest(title=title):
                self.assertFalse(self.verdict(create(title=title))[0])

    def test_a_good_skill_passes(self):
        self.assertTrue(check_operation(create(requirements=["tool:npm"]), self.ctx()).ok)

    def test_name_shape(self):
        longest = ("word-" * 13)[:64 - len("learned-")]
        for name in ("pr-1234-fix", "Deploy", longest + "x", "learned-x", "", "-a", "a-", "a--b", "a_b",
                     "a b", "release-a-package\n", "step-12", "r\u00e9lease"):
            with self.subTest(name=name):
                self.assertFalse(self.verdict(create(name=name))[0])
        for name in ("release-a-package", longest, "py3-tool", "v1-v2-notes"):
            with self.subTest(name=name):
                self.assertTrue(self.verdict(create(name=name))[0])

    def test_the_prefix_and_the_name_together_fit_the_skill_name_limit(self):
        for prefix in ("learned-", "p-", "team-skills-"):
            room = 64 - len(prefix)
            with self.subTest(prefix=prefix):
                self.assertTrue(self.verdict(create(name="a" * room), prefix=prefix)[0])
                self.assertEqual(self.verdict(create(name="a" * (room + 1)), prefix=prefix)[:2],
                                 (False, "bad-name"))

    def test_a_live_skill_of_the_same_normalized_name_blocks_a_create(self):
        self.put(name="Release_A_Package")
        self.assertEqual(self.verdict(create())[:2], (False, "name-taken"))
        self.assertTrue(self.verdict(create(name="release-a-site"))[0])

    def test_an_archived_skill_does_not_block_a_create(self):
        self.put(name=NAME, status="archived")
        self.assertTrue(self.verdict(create())[0])

    def test_a_tombstoned_name_blocks_a_create(self):
        gone = self.put(name=NAME)
        items.tombstone(self.conn, gone, None)
        self.assertEqual(self.verdict(create())[:2], (False, "tombstoned"))
        self.assertEqual(self.verdict(create(name="release-a-packages"))[:2], (False, "tombstoned"))
        self.assertTrue(self.verdict(create(name="deploy-the-docs"))[0])

    def test_description_must_be_trigger_shaped_and_short(self):
        for text in ("Publishes a package", "use when lower case", " Use when padded",
                     "Use when " + "x" * 292, "Use when one\nline break"):
            with self.subTest(text=text[:20]):
                self.assertFalse(self.verdict(create(description=text))[0])
        self.assertTrue(self.verdict(create(description="Use when " + "x" * 291))[0])

    def test_all_four_sections_are_required(self):
        for heading in ("When to use", "Steps", "Pitfalls", "Verification"):
            with self.subTest(missing=heading):
                body = BODY.replace("## " + heading, "### " + heading)
                self.assertEqual(self.verdict(create(body=body))[:2], (False, "bad-sections"))
        extra = BODY + "\n\n## Notes\nMore."
        self.assertFalse(self.verdict(create(body=extra))[0])

    def test_long_body_is_a_form_failure(self):
        long_body = BODY + " " + " ".join(["word"] * 500)
        self.assertEqual(self.verdict(create(body=long_body)), (False, "too-long", True))
        short = BODY.split("\n## Pitfalls")[0] + "\n## Pitfalls\nx\n\n## Verification\n" + " ".join(["w"] * 400)
        self.assertTrue(self.verdict(create(body=short))[0])

    def test_other_failures_are_not_form_failures(self):
        for op in (create(name="Bad"), create(description="x"), create(body="## Steps\nx")):
            self.assertFalse(self.verdict(op)[2])

    def test_three_and_three_requests_are_required(self):
        for tests in (TriggerTests(SHOULD[:2], SHOULD_NOT), TriggerTests(SHOULD, SHOULD_NOT + ["x"]),
                      TriggerTests(SHOULD, ["", " ", "x"])):
            self.assertEqual(self.verdict(create(trigger_tests=tests))[:2], (False, "bad-tests"))

    def test_skill_cap_per_repo(self):
        for n in range(3):
            self.put(name="skill-%s" % "abc"[n])
        self.assertEqual(self.verdict(create(), max_skills=3)[:2], (False, "skill-cap"))
        self.assertTrue(self.verdict(create(), max_skills=4)[0])

    def test_a_new_skill_is_repository_scoped_with_known_tags(self):
        self.assertEqual(self.verdict(create(about="user"))[:2], (False, "not-repo"))
        self.assertEqual(self.verdict(create(requirements=["tool:nope"]))[:2], (False, "unknown-tag"))

    def test_supporting_file_paths_are_checked(self):
        for path in ATTACKS:
            with self.subTest(path=path):
                self.assertEqual(self.verdict(create(files={"ok.md": "x", path: "y"}))[:2],
                                 (False, "bad-path"))
        self.assertTrue(self.verdict(create(files={"scripts/run.sh": "x", "refs/a_b-1.md": "y"}))[0])

    def test_colliding_file_names_are_refused(self):
        for files in ({"a.md": "x", "A.md": "y"}, {"dir": "x", "dir/b.md": "y"}):
            self.assertEqual(self.verdict(create(files=files))[:2], (False, "bad-path"))
        too_many = {"f%d.md" % n: "x" for n in range(11)}
        self.assertEqual(self.verdict(create(files=too_many))[:2], (False, "too-many-files"))

    def test_scans_cover_file_names_and_contents_first(self):
        secret = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3"
        self.assertEqual(self.verdict(create(files={"a.md": "token " + secret}))[:2], (False, "secret"))
        self.assertEqual(self.verdict(create(files={"a.md": "see " + HOME + "/x"}))[:2],
                         (False, "home-path"))
        self.assertEqual(self.verdict(create(name="Bad", files={"x.md": secret}))[:2], (False, "secret"))
        self.assertEqual(self.verdict(create(files={secret: "x"}))[:2], (False, "secret"))


class PatchChecksTest(SkillCase):
    def test_only_live_claudalyst_skills_in_scope_are_patchable(self):
        target = self.put()
        self.assertTrue(self.verdict(patch(target.id))[0])
        foreign = self.put(created_by_claudalyst=False, name="other-skill")
        archived = self.put(status="archived", name="old-skill")
        elsewhere = skill_item(repos=["repo-b"], name="elsewhere-skill")
        items.put(self.conn, elsewhere)
        for item_id in ("s-unknown", foreign.id, archived.id, elsewhere.id):
            with self.subTest(item=item_id):
                self.assertEqual(self.verdict(patch(item_id), offered={elsewhere.id})[:2],
                                 (False, "no-target"))

    def test_old_must_occur_exactly_once(self):
        target = self.put()
        self.assertEqual(self.verdict(patch(target.id, old="absent text"))[:2], (False, "old-mismatch"))
        self.assertEqual(self.verdict(patch(target.id, old="because"))[:2], (False, "old-ambiguous"))
        self.assertEqual(self.verdict(patch(target.id, old="Build", new="Build"))[:2], (False, "no-change"))

    def test_an_old_span_that_overlaps_itself_is_ambiguous(self):
        target = self.put(description="Use when the build build build fails",
                          files={"notes.md": "go go go"})
        self.assertEqual(self.verdict(patch(target.id, old="build build", new="build"))[:2],
                         (False, "old-ambiguous"))
        self.assertEqual(self.verdict(patch(target.id, file="notes.md", old="go go", new="go"))[:2],
                         (False, "old-ambiguous"))

    def test_description_is_patchable_and_the_result_is_checked(self):
        target = self.put()
        self.assertTrue(self.verdict(patch(target.id, old="deploying the site", new="deploying a site"))[0])
        self.assertFalse(self.verdict(patch(target.id, old="Use when", new="Run when"))[0])
        self.assertFalse(self.verdict(patch(target.id, old="## Steps", new="## Moves"))[0])
        self.assertEqual(self.verdict(patch(target.id, old="Install the published",
                                            new="Install " + " ".join(["w"] * 500)))[:3],
                         (False, "too-long", True))

    def test_a_patch_of_a_named_file(self):
        target = self.put()
        self.assertTrue(self.verdict(patch(target.id, file="scripts/run.sh", old="echo run", new="echo go"))[0])
        self.assertEqual(self.verdict(patch(target.id, file="scripts/run.sh", old="nope", new="x"))[:2],
                         (False, "old-mismatch"))
        self.assertEqual(self.verdict(patch(target.id, file="scripts/other.sh", old="a", new="b"))[:2],
                         (False, "old-mismatch"))

    def test_a_file_is_added_with_an_empty_old_only_when_it_does_not_exist(self):
        target = self.put()
        self.assertTrue(self.verdict(patch(target.id, file="refs/new.md", old="", new="notes"))[0])
        self.assertEqual(self.verdict(patch(target.id, file="scripts/run.sh", old="", new="x"))[:2],
                         (False, "old-mismatch"))
        self.assertEqual(self.verdict(patch(target.id, file=None, old="", new="x"))[:2],
                         (False, "old-mismatch"))
        full = self.put(name="full-folder", files={"f%d.md" % n: "x" for n in range(10)})
        self.assertEqual(self.verdict(patch(full.id, file="more.md", old="", new="x"))[:2],
                         (False, "too-many-files"))
        clash = self.verdict(patch(target.id, file="SCRIPTS/run.sh/x.md", old="", new="x"))
        self.assertEqual(clash[:2], (False, "bad-path"))

    def test_file_path_attacks_are_refused_on_a_patch(self):
        target = self.put()
        for path in ATTACKS:
            with self.subTest(path=path):
                self.assertEqual(self.verdict(patch(target.id, file=path, old="", new="x"))[:2],
                                 (False, "bad-path"))

    def test_secrets_in_a_patch_are_dropped_first(self):
        target = self.put()
        secret = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3"
        self.assertEqual(self.verdict(patch(target.id, new="Build " + secret))[:2], (False, "secret"))


class ContentChecksTest(SkillCase):
    def test_the_description_says_when_in_more_than_two_words(self):
        for text in ("Use when", "Use when   ", "Use when ...", "Use whenx"):
            with self.subTest(text=text):
                self.assertEqual(self.verdict(create(description=text))[:2], (False, "bad-description"))
        self.assertTrue(self.verdict(create(description="Use when deploying"))[0])

    def test_every_section_has_content(self):
        for heading in ("When to use", "Steps", "Pitfalls", "Verification"):
            with self.subTest(empty=heading):
                start = BODY.index("## " + heading)
                end = BODY.find("\n## ", start + 1)
                body = BODY[:start] + "## " + heading + "\n\n" + (BODY[end + 1:] if end >= 0 else "")
                self.assertEqual(self.verdict(create(body=body))[:2], (False, "bad-sections"))

    def test_a_patch_cannot_grow_the_body_or_a_file_past_the_creation_limits(self):
        target = self.put(files={"notes.md": "x"})
        filler = "y" * 12000
        self.assertEqual(self.verdict(patch(target.id, old="Install the published",
                                            new="Install " + filler))[:3],
                         (False, "too-long", True))
        self.assertEqual(self.verdict(patch(target.id, file="notes.md", old="x", new=filler + "z"))[:3],
                         (False, "too-long", True))
        self.assertEqual(self.verdict(patch(target.id, file="new.md", old="", new=filler + "z"))[:3],
                         (False, "too-long", True))
        self.assertTrue(self.verdict(patch(target.id, file="notes.md", old="x", new=filler))[0])

    def test_the_whole_patched_skill_is_scanned(self):
        target = self.put(files={"notes.md": "kept under /home/ here"})
        self.assertEqual(self.verdict(patch(target.id, file="notes.md", old=" here",
                                            new="other/x here"))[:2], (False, "home-path"))
        planted = self.put(name="planted-skill", files={"notes.md": "see /home/other/x"})
        self.assertEqual(self.verdict(patch(planted.id))[:2], (False, "home-path"))


class SafePathTest(unittest.TestCase):
    def test_attacks_and_plain_names(self):
        for path in ATTACKS:
            with self.subTest(path=path):
                self.assertFalse(skillfile.safe_relative_path(path))
        self.assertFalse(skillfile.safe_relative_path(cast(Any, None)))
        for path in ("a.md", "scripts/run.sh", "a/b/c/d.txt", "Docs_1/file-2.tar.gz", "x/SKILL.md"):
            with self.subTest(path=path):
                self.assertTrue(skillfile.safe_relative_path(path))


class ApplyCase(SkillCase):
    def setUp(self):
        super().setUp()
        candidates = [Candidate(type="procedure", title="t", lesson="l", evidence=[0], why="w"),
                      Candidate(type="skill_feedback", title="t", lesson="l", evidence=[0], why="w",
                                quote="a quote of about twenty characters", target="deploy-a-site")]
        self.actx = ApplyContext(self.conn, self.env.paths, "repo-a", "sess-1", "seg-1", 100.0, candidates)

    def apply(self, ops, skips=()):
        return apply.apply_operations(self.actx, list(ops), list(skips))

    def actions(self, item_id: str) -> List[str]:
        return [c.action for c in items.changes_since(self.conn, 0.0) if c.item_id == item_id]


class CreateApplyTest(ApplyCase):
    def test_create_is_repo_scoped_unconfirmed_and_mirrored(self):
        [a] = self.apply([create(requirements=["tool:npm"], files={"scripts/run.sh": "echo run\n"})])
        self.assertEqual((a.op, a.action), ("create_skill", "created"))
        item = got(self.conn, a.item_id)
        self.assertEqual((item.kind, item.status, item.user_scope, item.repos),
                         ("skill", "unconfirmed", False, ["repo-a"]))
        self.assertEqual((item.name, item.description, item.body, item.requirements, item.origin_repo),
                         (NAME, DESCRIPTION, BODY, ["tool:npm"], "repo-a"))
        self.assertTrue(item.created_by_claudalyst)
        self.assertIn("created", self.actions(a.item_id))
        folder = self.env.paths.skills / a.item_id
        text = (folder / "SKILL.md").read_text(encoding="utf-8")
        parsed = skillfile.parse_skill_md(text)
        assert parsed is not None
        self.assertEqual((parsed.item_id, parsed.version, parsed.name), (a.item_id, 1, NAME))
        self.assertIn(skillfile.UNCONFIRMED_LINE, text)
        self.assertEqual((folder / "scripts" / "run.sh").read_text(encoding="utf-8"), "echo run\n")
        [ev] = items.evidence_for(self.conn, a.item_id)
        self.assertEqual((ev.session_id, ev.segment_ref, ev.quote), ("sess-1", "seg-1", None))

    def test_a_user_scope_request_never_makes_a_user_skill(self):
        [a] = self.apply([create(about="user")])
        self.assertEqual(got(self.conn, a.item_id).repos, ["repo-a"])
        self.assertFalse(got(self.conn, a.item_id).user_scope)

    def test_unsafe_file_names_are_refused_before_any_write(self):
        for path in ATTACKS:
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    self.apply([create(name="other-skill", files={path: "x"})])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM items").fetchone()["n"], 0)
        self.assertEqual(list(self.env.paths.skills.iterdir()), [])

    def test_a_name_that_became_taken_or_tombstoned_is_stale(self):
        taken = self.put(name=NAME)
        with self.assertRaises(apply.Stale):
            self.apply([create()])
        items.tombstone(self.conn, taken, None)
        with self.assertRaises(apply.Stale):
            self.apply([create()])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM items").fetchone()["n"], 1)

    def test_a_failed_operation_rolls_everything_back(self):
        with self.assertRaises(apply.Stale):
            self.apply([create(), patch("s-unknown")])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) AS n FROM items").fetchone()["n"], 0)
        self.assertEqual(list(self.env.paths.skills.iterdir()), [])

    def test_a_skip_covered_by_a_skill_confirms_it(self):
        target = self.put()
        [a] = self.apply([], [Skip(candidate=1, reason="covered", covered_by=target.id)])
        self.assertEqual((a.action, got(self.conn, target.id).confirmations), ("confirmed", 1))


class PatchApplyTest(ApplyCase):
    def setUp(self):
        super().setUp()
        self.target = self.put(status="confirmed")
        items.mirror_files(self.env.paths, got(self.conn, self.target.id))

    def test_body_patch_archives_the_previous_version_and_counts_the_effect(self):
        before = got(self.conn, self.target.id)
        [a] = self.apply([patch(self.target.id)])
        self.assertEqual((a.op, a.action), ("patch_skill", "patched"))
        item = got(self.conn, self.target.id)
        self.assertEqual((item.version, item.status), (before.version + 1, "unconfirmed"))
        self.assertIn("Build from a fresh clone", item.body)
        self.assertNotIn("Build from a clean checkout", item.body)
        self.assertEqual((item.confirmations, item.contradictions), (0, 1))
        archived = self.env.paths.archive / item.id / str(before.version)
        self.assertIn("Build from a clean checkout", (archived / "SKILL.md").read_text(encoding="utf-8"))
        self.assertTrue((archived / "scripts" / "run.sh").is_file())
        current = (self.env.paths.skills / item.id / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Build from a fresh clone", current)
        for action in ("status:unconfirmed", "contradicted", "evidence"):
            self.assertIn(action, self.actions(item.id))
        [ev] = items.evidence_for(self.conn, item.id)
        self.assertEqual(ev.quote, self.actx.candidates[0].quote)

    def test_confirming_patch_counts_a_confirmation(self):
        self.apply([patch(self.target.id, effect="confirms")])
        item = got(self.conn, self.target.id)
        self.assertEqual((item.confirmations, item.contradictions), (1, 0))

    def test_description_patch(self):
        self.apply([patch(self.target.id, old="deploying the site", new="deploying a site")])
        self.assertEqual(got(self.conn, self.target.id).description, "Use when deploying a site")

    def test_file_patch_and_file_add(self):
        self.apply([patch(self.target.id, file="scripts/run.sh", old="echo run", new="echo go"),
                    patch(self.target.id, file="refs/new.md", old="", new="notes")])
        item = got(self.conn, self.target.id)
        self.assertEqual(item.files, {"scripts/run.sh": "echo go\n", "refs/new.md": "notes"})
        archive = self.env.paths.archive / item.id
        self.assertEqual([p.name for p in archive.iterdir()], ["1"])
        folder = self.env.paths.skills / item.id
        self.assertEqual((folder / "refs" / "new.md").read_text(encoding="utf-8"), "notes")

    def test_stale_conditions_raise_and_change_nothing(self):
        cases = [patch(self.target.id, old="absent"), patch(self.target.id, old="because"),
                 patch(self.target.id, file="scripts/run.sh", old="", new="x"),
                 patch(self.target.id, file="scripts/gone.sh", old="a", new="b"),
                 patch("s-unknown")]
        for op in cases:
            with self.subTest(old=op.old, file=op.file):
                with self.assertRaises(apply.Stale):
                    self.apply([op])
        item = got(self.conn, self.target.id)
        self.assertEqual((item.version, item.body, item.status), (1, BODY, "confirmed"))
        self.assertFalse((self.env.paths.archive / item.id).exists())

    def test_an_old_span_that_overlaps_itself_is_stale(self):
        item = self.put(name="echo-skill", description="Use when the build build build fails",
                        files={"notes.md": "go go go"})
        for op in (patch(item.id, old="build build", new="build"),
                   patch(item.id, file="notes.md", old="go go", new="go")):
            with self.subTest(file=op.file):
                with self.assertRaises(apply.Stale):
                    self.apply([op])
        self.assertEqual(got(self.conn, item.id).version, 1)

    def test_a_merge_that_no_longer_passes_the_checks_is_stale(self):
        long_tail = " ".join(["word"] * 495)
        big = self.put(name="big-skill", body=BODY.replace("import it.", "import it. " + long_tail))
        with self.assertRaises(apply.Stale):
            self.apply([patch(big.id, old="Build from a clean checkout",
                              new="Build from a clean checkout " + " ".join(["more"] * 40))])
        self.assertEqual(got(self.conn, big.id).version, 1)
        self.assertFalse((self.env.paths.archive / big.id).exists())

    def test_foreign_and_archived_skills_are_never_patched(self):
        foreign = self.put(created_by_claudalyst=False, name="other-skill")
        archived = self.put(status="archived", name="old-skill")
        for item in (foreign, archived):
            with self.assertRaises(apply.Stale):
                self.apply([patch(item.id)])

    def test_a_patch_that_changes_nothing_or_names_an_unsafe_file_is_refused(self):
        with self.assertRaises(ValueError):
            self.apply([patch(self.target.id, old="Build", new="Build")])
        for path in ATTACKS:
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    self.apply([patch(self.target.id, file=path, old="", new="x")])
        self.assertEqual(got(self.conn, self.target.id).version, 1)

    def test_rule_and_skill_operations_apply_together(self):
        from claudalyst.operations import CreateRule
        rule = CreateRule(candidate=0, title="Small commits", text="Prefer small commits, because review is easier.",
                          why="review", about="repo")
        applied = self.apply([rule, create(name="another-skill"), patch(self.target.id)])
        self.assertEqual(sorted(a.op for a in applied), ["create_rule", "create_skill", "patch_skill"])


if __name__ == "__main__":
    unittest.main()
