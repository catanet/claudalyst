"""Weekly upkeep: staleness, budgets, merge candidates and the merge job."""

import dataclasses
import io
import json
import os
import random
import unittest
from contextlib import closing
from typing import Any, Dict, List, Optional
from unittest import mock

from claudalyst import cli, db, items, review, upkeep, upkeep_due
from claudalyst.config import Config
from claudalyst.jobs import Job
from claudalyst.locks import Lock
from claudalyst.pipeline import Deps
from claudalyst.schemas import SchemaError
from tests.helpers import ScriptedRunner, temp_env

DAY = 86400.0
NOW = 1_000_000_000.0
ACCOUNT = "acct-one"
BODY = ("## When to use\nWhen a package is ready to be published.\n\n"
        "## Steps\n1. Build from a clean checkout, because stale output hides errors.\n"
        "2. Publish with the release tag, because the tag names the files.\n\n"
        "## Pitfalls\nNever publish from a dirty tree, because the files then differ from the tag.\n\n"
        "## Verification\nInstall the published package in an empty folder and import it.")
SECRET = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3"
LONG_RULE = " ".join(["word"] * 30)
LETTERS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"


def make_item(kind: str = "rule", **kw: Any) -> items.Item:
    base = dict(id=items.new_id(kind), kind=kind, status="unconfirmed", user_scope=False,
                repos=["repo-a"], requirements=[], origin_repo="repo-a",
                created=NOW - 200 * DAY)  # type: Dict[str, Any]
    base.update(kw)
    return items.Item(**base)


def merge_answer(keep: str, absorb: List[str], old: Optional[str] = None,
                 new: Optional[str] = None, about: str = "repo") -> dict:
    return {"merges": [{"keep": keep, "absorb": absorb, "old": old, "new": new,
                        "about": about}]}


class StaleActionsTests(unittest.TestCase):
    def actions(self, *pool: items.Item) -> Dict[str, str]:
        return dict(upkeep.stale_actions(list(pool), NOW, Config()))

    def test_unconfirmed_skill_is_archived_after_thirty_days_unloaded(self) -> None:
        old = make_item("skill", last_loaded=NOW - 31 * DAY)
        fresh = make_item("skill", last_loaded=NOW - 29 * DAY)
        self.assertEqual(self.actions(old, fresh), {old.id: "archive"})

    def test_confirmed_skill_is_flagged_not_archived_after_ninety_days(self) -> None:
        old = make_item("skill", status="confirmed", last_loaded=NOW - 91 * DAY)
        fresh = make_item("skill", status="confirmed", last_loaded=NOW - 89 * DAY)
        self.assertEqual(self.actions(old, fresh), {old.id: "flag"})

    def test_unconfirmed_rule_is_flagged_after_ninety_days_without_evidence(self) -> None:
        old = make_item("rule", last_evidence=NOW - 91 * DAY)
        fresh = make_item("rule", last_evidence=NOW - 89 * DAY)
        confirmed = make_item("rule", status="confirmed", last_evidence=NOW - 400 * DAY)
        self.assertEqual(self.actions(old, fresh, confirmed), {old.id: "flag"})

    def test_the_day_count_itself_is_stale(self) -> None:
        skill = make_item("skill", last_loaded=NOW - 30 * DAY)
        kept = make_item("skill", last_loaded=NOW - 30 * DAY + 1)
        confirmed = make_item("skill", status="confirmed", last_loaded=NOW - 90 * DAY)
        rule = make_item("rule", last_evidence=NOW - 90 * DAY)
        self.assertEqual(self.actions(skill, kept, confirmed, rule),
                         {skill.id: "archive", confirmed.id: "flag", rule.id: "flag"})

    def test_creation_time_stands_in_for_a_missing_load_or_evidence_time(self) -> None:
        skill = make_item("skill", created=NOW - 31 * DAY, last_loaded=None)
        rule = make_item("rule", created=NOW - 91 * DAY, last_evidence=0.0)
        young = make_item("skill", created=NOW - DAY, last_loaded=None)
        self.assertEqual(self.actions(skill, rule, young),
                         {skill.id: "archive", rule.id: "flag"})

    def test_only_live_items_created_by_claudalyst_are_judged(self) -> None:
        foreign = make_item("skill", created_by_claudalyst=False, last_loaded=NOW - 99 * DAY)
        archived = make_item("skill", status="archived", last_loaded=NOW - 99 * DAY)
        self.assertEqual(self.actions(foreign, archived), {})


class DueTests(unittest.TestCase):
    def test_due_after_interval(self) -> None:
        with temp_env() as te, closing(te.conn()) as conn:
            self.assertTrue(upkeep.due(conn, NOW, 7))
            db.meta_set(conn, upkeep.LAST_KEY, repr(NOW))
            self.assertFalse(upkeep.due(conn, NOW + 6 * DAY, 7))
            self.assertTrue(upkeep.due(conn, NOW + 7 * DAY, 7))

    def test_a_recent_attempt_delays_the_next_one(self) -> None:
        with temp_env() as te, closing(te.conn()) as conn:
            db.meta_set(conn, upkeep.TRIED_KEY, repr(NOW))
            self.assertFalse(upkeep.due(conn, NOW + 60, 7))
            self.assertTrue(upkeep.due(conn, NOW + upkeep_due.RETRY_S, 7))
            db.meta_set(conn, upkeep.LAST_KEY, repr(NOW))
            self.assertFalse(upkeep.due(conn, NOW + upkeep_due.RETRY_S, 7))

    def test_running_means_a_fresh_lock_file(self) -> None:
        with temp_env() as te:
            self.assertFalse(upkeep_due.running(te.paths, NOW))
            lock = te.paths.locks / upkeep_due.LOCK_NAME
            lock.write_text("{}", encoding="utf-8")
            os.utime(str(lock), (NOW, NOW))
            self.assertTrue(upkeep_due.running(te.paths, NOW + 10))
            self.assertFalse(upkeep_due.running(te.paths, NOW + upkeep_due.LOCK_STALE_S + 1))

    def test_unreadable_or_far_future_record_is_due(self) -> None:
        with temp_env() as te, closing(te.conn()) as conn:
            for value in ("never", "nan", repr(NOW + 30 * DAY)):
                db.meta_set(conn, upkeep.LAST_KEY, value)
                self.assertTrue(upkeep.due(conn, NOW, 7), value)


class UpkeepCase(unittest.TestCase):
    def setUp(self) -> None:
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.paths = self.env.paths
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)

    def repo(self, name: str) -> str:
        db.repo_insert_if_absent(self.conn, db.RepoRow(
            id=name, kind="path", identity=name, root="/work/" + name, common_dir=None))
        return name

    def add(self, kind: str = "rule", **kw: Any) -> items.Item:
        for repo_id in kw.get("repos", ["repo-a"]):
            self.repo(repo_id)
        if kind == "rule":
            kw.setdefault("text", "Run the formatter before every commit.")
            kw.setdefault("why", "the CI rejects unformatted code")
        else:
            kw.setdefault("name", "release-a-package")
            kw.setdefault("description", "Use when publishing a package")
            kw.setdefault("body", BODY)
        item = make_item(kind, **kw)
        items.put(self.conn, item)
        return self.get(item.id)

    def get(self, item_id: str) -> items.Item:
        item = items.get(self.conn, item_id)
        assert item is not None
        return item

    def queued(self) -> List[Dict[str, Any]]:
        return [json.loads(p.read_text(encoding="utf-8"))
                for p in sorted(self.paths.jobs_pending.glob("*.json"))]

    def upkeep(self, cfg: Optional[Config] = None, account: str = ACCOUNT,
               now: float = NOW, force: bool = True) -> None:
        upkeep.run_upkeep(self.conn, self.paths, cfg or Config(), account, now, force)

    def logged(self, event: str) -> List[Dict[str, Any]]:
        path = self.paths.logs / "claudalyst.log"
        if not path.exists():
            return []
        found = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        return [r for r in found if r["event"] == event]

    def skills(self, count: int) -> None:
        """Skills too unlike each other to be merge candidates."""
        for n in range(count):
            word = random.Random(n).sample(LETTERS, 40)
            self.add("skill", name="".join(word[:8]), last_loaded=NOW,
                     description="Use when " + "".join(word[8:]))


class RunUpkeepTests(UpkeepCase):
    def test_staleness_actions(self) -> None:
        unconfirmed = self.add("skill", name="old-skill", last_loaded=NOW - 40 * DAY)
        confirmed = self.add("skill", name="quiet-skill", status="confirmed",
                             last_loaded=NOW - 100 * DAY)
        rule = self.add("rule", last_evidence=NOW - 100 * DAY)
        self.upkeep()
        self.assertEqual(self.get(unconfirmed.id).status, "archived")
        self.assertEqual(self.get(confirmed.id).status, "confirmed")
        self.assertTrue(self.get(confirmed.id).stale_flag)
        self.assertEqual(self.get(rule.id).status, "unconfirmed")
        self.assertTrue(self.get(rule.id).stale_flag)
        in_scope = {i.id for i in items.in_scope(self.conn, "repo-a")}
        self.assertTrue({confirmed.id, rule.id} <= in_scope)
        self.assertNotIn(unconfirmed.id, in_scope)

    def test_archived_skill_can_be_restored(self) -> None:
        skill = self.add("skill", last_loaded=NOW - 40 * DAY)
        self.upkeep()
        items.restore(self.conn, skill.id, None)
        self.assertIn(self.get(skill.id).status, items.LIVE)

    def test_nothing_is_deleted(self) -> None:
        self.add("skill", last_loaded=NOW - 40 * DAY)
        self.add("rule", last_evidence=NOW - 100 * DAY)
        before = self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        self.upkeep()
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], before)

    def test_flag_is_cleared_once_the_item_is_in_use_again(self) -> None:
        skill = self.add("skill", status="confirmed", last_loaded=NOW - 100 * DAY)
        self.upkeep()
        self.assertTrue(self.get(skill.id).stale_flag)
        items.record_load(self.conn, skill.id, NOW + DAY)
        self.upkeep(now=NOW + 2 * DAY)
        self.assertFalse(self.get(skill.id).stale_flag)

    def test_records_the_run_so_it_is_not_due_again(self) -> None:
        self.assertTrue(upkeep.due(self.conn, NOW, 7))
        self.upkeep()
        self.assertFalse(upkeep.due(self.conn, NOW + DAY, 7))
        self.assertTrue(upkeep.due(self.conn, NOW + 8 * DAY, 7))

    def test_a_second_pass_that_finds_upkeep_just_done_does_nothing(self) -> None:
        self.upkeep(force=False)
        late = self.add("skill", last_loaded=NOW - 40 * DAY)
        self.upkeep(force=False, now=NOW + DAY)
        self.assertEqual(self.get(late.id).status, "unconfirmed")
        self.assertTrue(self.logged("upkeep-recent"))
        self.upkeep(force=False, now=NOW + 8 * DAY)
        self.assertEqual(self.get(late.id).status, "archived")

    def test_a_pass_that_lost_the_lock_queues_nothing_and_records_nothing(self) -> None:
        self.skills(31)
        with mock.patch.object(Lock, "held", return_value=False):
            self.upkeep()
        self.assertEqual(self.queued(), [])
        self.assertTrue(self.logged("upkeep-lock-lost"))
        self.assertIsNone(db.meta_get(self.conn, upkeep_due.LAST_KEY))
        self.assertTrue(upkeep.due(self.conn, NOW + upkeep_due.RETRY_S, 7))

    def test_a_load_cannot_land_between_the_staleness_check_and_the_archive(self) -> None:
        skill = self.add("skill", last_loaded=NOW - 40 * DAY)
        other = self.env.conn(busy_timeout=0.01)
        self.addCleanup(other.close)
        outcomes = []  # type: List[str]
        real = upkeep.stale_actions
        calls = []  # type: List[int]

        def spy(pool: List[items.Item], now: float, cfg: Config) -> List[Any]:
            calls.append(1)
            if len(calls) == 2:  # the recheck of the one item, after the scan
                try:
                    items.record_load(other, skill.id, NOW)
                    outcomes.append("landed")
                except Exception as exc:
                    outcomes.append(type(exc).__name__)
            return real(pool, now, cfg)

        with mock.patch.object(upkeep, "stale_actions", spy):
            self.upkeep()
        self.assertEqual(outcomes, ["OperationalError"])
        self.assertEqual(self.get(skill.id).status, "archived")

    def test_a_confirmation_after_the_scan_prevents_the_archive(self) -> None:
        skill = self.add("skill", last_loaded=NOW - 40 * DAY)
        real = upkeep.stale_actions
        calls = []  # type: List[int]

        def spy(pool: List[items.Item], now: float, cfg: Config) -> List[Any]:
            calls.append(1)
            found = real(pool, now, cfg)
            if len(calls) == 1:  # the scan has named the skill; it is confirmed before the recheck
                items.set_status(self.conn, skill.id, "confirmed")
            return found

        with mock.patch.object(upkeep, "stale_actions", spy):
            self.upkeep()
        self.assertEqual(self.get(skill.id).status, "confirmed")

    def test_a_failed_run_leaves_an_attempt_that_delays_the_retry(self) -> None:
        with mock.patch.object(upkeep, "_queue_merges", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.upkeep()
        self.assertFalse((self.paths.locks / upkeep.LOCK_NAME).exists())
        self.assertFalse(upkeep.due(self.conn, NOW + 60, 7))
        self.assertTrue(upkeep.due(self.conn, NOW + upkeep_due.RETRY_S, 7))

    def test_machine_lock_prevents_overlap(self) -> None:
        skill = self.add("skill", last_loaded=NOW - 40 * DAY)
        other = Lock(self.paths.locks / upkeep.LOCK_NAME, 600.0)
        self.assertTrue(other.acquire())
        self.upkeep()
        self.assertEqual(self.get(skill.id).status, "unconfirmed")
        self.assertTrue(upkeep.due(self.conn, NOW, 7))
        other.release()
        self.upkeep()
        self.assertEqual(self.get(skill.id).status, "archived")
        self.assertFalse((self.paths.locks / upkeep.LOCK_NAME).exists())

    def test_over_budget_queues_merge_on_given_account(self) -> None:
        self.skills(31)
        self.upkeep()
        (job,) = self.queued()
        self.assertEqual((job["kind"], job["account"]), ("merge", ACCOUNT))
        self.assertEqual(job["payload"]["key"], "skills:repo-a")
        self.assertTrue(job["payload"]["reason"])
        self.upkeep()
        self.assertEqual(len(self.queued()), 1)

    def test_a_repository_at_the_limit_queues_nothing(self) -> None:
        self.skills(30)
        self.upkeep()
        self.assertEqual(self.queued(), [])

    def test_rules_over_their_budget_queue_one_merge_per_scope(self) -> None:
        cfg = dataclasses.replace(Config(), user_rule_budget=60, repo_rule_budget=60)
        for n in range(3):
            self.add("rule", user_scope=True, repos=[], text="User rule number %d goes here" % n)
            self.add("rule", text="Repository rule number %d goes here" % n)
        self.upkeep(cfg)
        keys = [j["payload"]["key"] for j in self.queued()]
        self.assertEqual(sorted(k for k in keys if k.startswith("rules:")),
                         ["rules:repo-a", "rules:user"])
        self.assertTrue(all(j["account"] == ACCOUNT for j in self.queued()))

    def test_a_rule_that_only_the_heading_pushes_over_budget_queues_a_merge(self) -> None:
        cfg = dataclasses.replace(Config(), repo_rule_budget=60)
        self.add("rule", status="confirmed", why="", text="Run the formatter before commit")
        self.upkeep(cfg)
        keys = [j["payload"]["key"] for j in self.queued()]
        self.assertEqual(keys, ["rules:repo-a"])

    def test_similar_items_that_share_a_tag_queue_a_group_job(self) -> None:
        one = self.add("rule", text="Run the formatter before every commit.",
                       requirements=["tool:fmt"])
        two = self.add("rule", repos=["repo-b"], text="Run the formatter before each commit.",
                       requirements=["tool:fmt"])
        self.add("rule", repos=["repo-c"], text="Run the formatter before every commit.")
        self.upkeep()
        (job,) = self.queued()
        self.assertTrue(job["payload"]["key"].startswith("group:"))
        self.assertEqual(sorted(job["payload"]["ids"]), sorted([one.id, two.id]))
        self.upkeep()
        self.assertEqual(len(self.queued()), 1)


    def test_a_judged_group_is_not_queued_again_until_an_item_changes(self) -> None:
        one = self.add("rule", text="Run the formatter before every commit.",
                       requirements=["tool:fmt"])
        two = self.add("rule", repos=["repo-b"], text="Run the formatter before each commit.",
                       requirements=["tool:fmt"])
        self.upkeep()
        (queued,) = self.queued()
        for path in self.paths.jobs_pending.glob("*.json"):
            path.unlink()
        upkeep.process_merge(Job(id="j", kind="merge", account=ACCOUNT, cwd="", repo_id="",
                                 env_tag="", payload=queued["payload"]),
                             Deps(paths=self.paths, conn=self.conn, cfg=Config(),
                                  runner=ScriptedRunner([{"merges": []}]), clock=lambda: NOW,
                                  home=str(self.env.home)))
        self.upkeep()
        self.assertEqual(self.queued(), [])
        changed = self.get(two.id)
        changed.text = "Run the formatter before each commit, please."
        items.put(self.conn, changed)
        self.upkeep()
        self.assertEqual([j["payload"]["ids"] for j in self.queued()], [queued["payload"]["ids"]])
        self.assertIn(one.id, queued["payload"]["ids"])

    def test_a_queued_group_never_shows_a_rule_since_corrected_to_another_subject(self) -> None:
        self.add("rule", text="Run the formatter before every commit.", requirements=["tool:fmt"])
        two = self.add("rule", text="Run the formatter before each commit.",
                       requirements=["tool:fmt"])
        self.upkeep()
        (queued,) = self.queued()
        job = Job(id="j", kind="merge", account=ACCOUNT, cwd="", repo_id="", env_tag="",
                  payload=queued["payload"])
        self.assertEqual(len(upkeep.prepare_merge(self.conn, job)[0]), 2)
        corrected = self.get(two.id)
        corrected.text, corrected.status = "Never commit the deploy credentials.", "confirmed"
        items.put(self.conn, corrected)
        self.assertEqual(upkeep.prepare_merge(self.conn, job), ([], "too-few-items"))


class MergeGroupTests(UpkeepCase):
    def groups(self) -> List[List[str]]:
        return upkeep.merge_groups(self.conn, Config())

    def test_pairs_need_a_shared_tag_or_both_user_scope(self) -> None:
        a = self.add("rule", requirements=["t:one"])
        b = self.add("rule", repos=["repo-b"], requirements=["t:one"])
        c = self.add("rule", repos=["repo-c"])
        u1 = self.add("rule", user_scope=True, repos=[])
        u2 = self.add("rule", user_scope=True, repos=[])
        found = sorted(sorted(g) for g in self.groups())
        self.assertEqual(found, sorted([sorted([a.id, b.id]), sorted([u1.id, u2.id])]))
        self.assertNotIn(c.id, [i for g in found for i in g])

    def test_skills_with_no_requirements_are_paired_when_names_or_descriptions_are_alike(self) -> None:
        a = self.add("skill", name="release-a-package", description="Use when publishing a package")
        b = self.add("skill", name="release-the-package", repos=["repo-b"],
                     description="Use when shipping a library")
        c = self.add("skill", name="zebra-grazing", repos=["repo-c"],
                     description="Use when feeding animals at the zoo")
        d = self.add("rule", repos=["repo-b"], text="Run the formatter before every commit.")
        e = self.add("rule", repos=["repo-c"], text="Run the formatter before every commit.")
        found = [sorted(g) for g in self.groups()]
        self.assertEqual(found, [sorted([a.id, b.id])])
        self.assertTrue({c.id, d.id, e.id}.isdisjoint(found[0]))

    def test_never_across_kinds_and_only_when_similar(self) -> None:
        self.add("rule", user_scope=True, repos=[], text="Run the formatter first.")
        self.add("skill", user_scope=True, repos=[], name="run-the-formatter-first",
                 description="Run the formatter first.")
        self.add("rule", user_scope=True, repos=[], text="Zebras graze on open grassland.")
        self.assertEqual(self.groups(), [])

    def test_a_local_copy_is_never_grouped_with_the_skill_it_copies(self) -> None:
        shared = self.add("skill", name="release-a-package", repos=["repo-a"])
        self.add("skill", name="release-a-package", repos=["repo-b"], origin_repo="repo-b",
                 forked_from=shared.id)
        self.assertEqual(self.groups(), [])

    def test_a_local_copy_never_joins_its_originals_group(self) -> None:
        original = self.add("skill", name="release-a-package", repos=["repo-a"])
        copy = self.add("skill", name="release-a-package", repos=["repo-b"],
                        origin_repo="repo-b", forked_from=original.id)
        third = self.add("skill", name="release-the-package", repos=["repo-c"],
                         origin_repo="repo-c")
        groups = self.groups()
        self.assertIn(third.id, [i for g in groups for i in g])
        self.assertFalse([g for g in groups if original.id in g and copy.id in g])

    def test_a_copy_of_a_local_copy_is_never_grouped_with_the_first_original(self) -> None:
        # One repository, so only the lineage, not a copy's repositories, keeps them apart.
        original = self.add("skill", name="release-a-package", repos=["repo-a"])
        copy = self.add("skill", name="release-a-package", repos=["repo-a"],
                        forked_from=original.id)
        self.add("skill", name="release-a-package", repos=["repo-a"], forked_from=copy.id)
        items.set_status(self.conn, copy.id, "archived")
        self.assertEqual(self.groups(), [])

    def test_a_local_copy_is_grouped_only_within_the_repositories_it_lives_in(self) -> None:
        original = self.add("skill", name="release-a-package", repos=["repo-c"])
        items.set_status(self.conn, original.id, "archived")
        copy = self.add("skill", name="release-a-package", repos=["repo-b"],
                        origin_repo="repo-b", forked_from=original.id)
        wider = self.add("skill", name="release-the-package", repos=["repo-a", "repo-b"])
        self.assertEqual(self.groups(), [])
        here = self.add("skill", name="release-the-package", repos=["repo-b"],
                        origin_repo="repo-b")  # pairs with either; never a group of all three
        self.assertFalse([g for g in self.groups() if copy.id in g and wider.id in g])
        items.set_status(self.conn, wider.id, "archived")
        self.assertEqual(self.groups(), [sorted([copy.id, here.id])])

    def test_non_claudalyst_items_never_merged(self) -> None:
        for _ in range(2):
            self.add("skill", user_scope=True, repos=[], created_by_claudalyst=False)
        self.assertEqual(self.groups(), [])

    def test_groups_hold_at_most_ten_and_are_disjoint(self) -> None:
        for n in range(13):
            self.add("rule", user_scope=True, repos=[],
                     text="Run the formatter before commit %d." % n)
        groups = self.groups()
        self.assertTrue(groups)
        self.assertTrue(all(2 <= len(g) <= upkeep.MAX_GROUP for g in groups))
        flat = [i for g in groups for i in g]
        self.assertEqual(len(flat), len(set(flat)))


class MergeCase(UpkeepCase):
    def deps(self, *answers: Any) -> Deps:
        self.runner = ScriptedRunner(list(answers))
        return Deps(paths=self.paths, conn=self.conn, cfg=Config(), runner=self.runner,
                    clock=lambda: NOW, home=str(self.env.home))

    def job(self, *group: items.Item, key: str = "group:test", **payload: Any) -> Job:
        values = {"key": key, "reason": "similar", "ids": [i.id for i in group],
                  "revisions": {i.id: i.revision for i in group}}  # type: Dict[str, Any]
        values.update(payload)
        return Job(id="merge-1", kind="merge", account=ACCOUNT, cwd="", repo_id="", env_tag="",
                   payload=values)

    def merge(self, group: List[items.Item], answer: Any, **payload: Any) -> None:
        upkeep.process_merge(self.job(*group, **payload), self.deps(answer))

    def two_rules(self, **kw: Any) -> List[items.Item]:
        """Two similar rules learned in different repositories (they share repo-a)."""
        return [self.add("rule", text="Run the formatter before every commit.", **kw),
                self.add("rule", text="Run the formatter before each commit.",
                         **dict({"origin_repo": "repo-b"}, **kw))]

    def forget_judgments(self) -> None:
        self.conn.execute("DELETE FROM meta WHERE key LIKE 'merge-judged:%'")

    def dropped(self) -> List[Any]:
        return [r.get("reason") for r in self.logged("merge-dropped")]


class ProcessMergeTests(MergeCase):
    def test_absorbed_items_are_archived_and_never_deleted(self) -> None:
        keep, gone = self.two_rules()
        before = self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        self.merge([keep, gone], merge_answer(keep.id, [gone.id]))
        self.assertEqual(self.get(gone.id).status, "archived")
        self.assertEqual(self.get(gone.id).replaced_by, keep.id)
        self.assertIn(self.get(keep.id).status, items.LIVE)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0], before)

    STATE = ("status", "user_scope", "repos", "requirements", "origin_repo", "text", "why", "name",
             "description", "body", "files", "stale_flag", "confirmations", "contradictions",
             "evidence_count")

    def state(self, item_id: str) -> Dict[str, Any]:
        item = self.get(item_id)
        return {name: sorted(getattr(item, name)) if name == "repos" else getattr(item, name)
                for name in self.STATE}

    def test_merge_is_reversible(self) -> None:
        keep = self.add("skill", name="release-one", status="confirmed", repos=["repo-a"],
                        requirements=["os:linux", "os:darwin"], files={"notes.md": "x"})
        gone = self.add("skill", name="release-two", status="confirmed", repos=["repo-a", "repo-b"],
                        origin_repo="repo-b",
                        requirements=["os:darwin"])
        also = self.add("skill", name="release-three", repos=["repo-c"], requirements=["os:darwin"])
        items.add_evidence(self.conn, gone.id, items.Evidence("s1", "ref-1", "quote text", NOW))
        before = [self.state(i.id) for i in (keep, gone, also)]
        self.merge([keep, gone, also], merge_answer(keep.id, [gone.id, also.id], about="user",
                                                    old="clean checkout", new="clean checkout of the tag"))
        self.assertTrue(self.get(keep.id).user_scope)
        (record,) = db.merges_open(self.conn)
        self.assertEqual(sorted(upkeep.undo_merge(self.conn, record["id"])), sorted([gone.id, also.id]))
        self.assertEqual([self.state(i.id) for i in (keep, gone, also)], before)
        self.assertEqual((self.get(gone.id).replaced_by, self.get(also.id).replaced_by), (None, None))
        self.assertEqual(db.merges_open(self.conn), [])
        merged_text = items.version_content(self.conn, keep.id, keep.version + 1)
        assert merged_text is not None
        self.assertIn("of the tag", merged_text["body"])
        self.assertEqual(upkeep.undo_merge(self.conn, record["id"]), [])

    def test_a_merge_that_only_widens_the_scope_is_recorded_and_undone(self) -> None:
        keep, gone = self.two_rules()
        before = self.state(keep.id)
        self.merge([keep, gone], merge_answer(keep.id, [gone.id], about="user"))
        self.assertTrue(self.get(keep.id).user_scope)
        (record,) = db.merges_open(self.conn)
        upkeep.undo_merge(self.conn, record["id"])
        self.assertEqual(self.state(keep.id), before)

    def three_rules(self) -> List[items.Item]:
        return self.two_rules() + [self.add("rule", text="Run the formatter before any commit.")]

    def patched_merge(self, keep_id: str, gone: items.Item, old: str, new: str) -> int:
        self.merge([self.get(keep_id), gone], merge_answer(keep_id, [gone.id], old=old, new=new))
        return int(db.merges_open(self.conn)[0]["id"])

    def test_two_merges_on_one_kept_item_are_undone_newest_first(self) -> None:
        keep, a, b = self.three_rules()
        first = self.patched_merge(keep.id, a, "before every commit", "before every commit or push")
        second = self.patched_merge(keep.id, b, "or push", "or push or merge")
        self.assertEqual(upkeep.undo_merge(self.conn, second), [b.id])
        self.assertEqual(self.get(keep.id).text, "Run the formatter before every commit or push.")
        self.assertEqual(upkeep.undo_merge(self.conn, first), [a.id])
        self.assertEqual(self.state(keep.id)["text"], keep.text)
        self.assertEqual([self.get(i.id).status for i in (a, b)], ["unconfirmed"] * 2)

    def test_undoing_the_older_merge_first_is_refused_and_changes_nothing(self) -> None:
        keep, a, b = self.three_rules()
        first = self.patched_merge(keep.id, a, "before every commit", "before every commit or push")
        second = self.patched_merge(keep.id, b, "or push", "or push or merge")
        with self.assertRaises(upkeep.MergeChanged):
            upkeep.undo_merge(self.conn, first)
        self.assertEqual(self.get(a.id).status, "archived")
        self.assertEqual(self.get(keep.id).text, "Run the formatter before every commit or push or merge.")
        self.assertEqual(upkeep.undo_merge(self.conn, second), [b.id])
        self.assertEqual(upkeep.undo_merge(self.conn, first), [a.id])

    def edited_between_two_merges(self):
        """Merge A into K, a person edits K, merge B into K; returns (K, A, B, first, second)."""
        keep, a, b = self.three_rules()
        first = self.patched_merge(keep.id, a, "before every commit", "before every commit or push")
        edited = self.get(keep.id)
        edited.text = edited.text.rstrip(".") + ", always."
        items.put(self.conn, edited)
        second = self.patched_merge(keep.id, b, "always", "always or merge")
        return keep, a, b, first, second

    def test_an_edit_between_two_merges_survives_undoing_both_in_turn(self) -> None:
        keep, a, b, first, second = self.edited_between_two_merges()
        self.assertEqual(upkeep.undo_merge(self.conn, second), [b.id])
        edit = "Run the formatter before every commit or push, always."
        self.assertEqual(self.get(keep.id).text, edit)
        with self.assertRaises(upkeep.MergeChanged):
            upkeep.undo_merge(self.conn, first)
        self.assertEqual((self.get(keep.id).text, self.get(a.id).status), (edit, "archived"))

    def test_restoring_both_absorbed_items_keeps_the_edit_and_closes_the_records(self) -> None:
        keep, a, b, _first, _second = self.edited_between_two_merges()
        edit = "Run the formatter before every commit or push, always."
        for item in (b, a):
            review.restore(self.conn, self.paths, item.id, None)
        self.assertEqual(self.get(keep.id).text, edit)
        self.assertEqual([self.get(i.id).status for i in (a, b)], ["unconfirmed"] * 2)
        self.assertEqual(db.merges_open(self.conn), [])
        self.assertIn("merge-closed", [c.action for c in items.changes_since(self.conn, 0.0)
                                       if c.item_id == keep.id])

    def test_a_merge_stays_open_while_an_absorbed_item_is_still_archived(self) -> None:
        keep, a, b = self.three_rules()
        self.merge([keep, a, b], merge_answer(keep.id, [a.id, b.id]))
        (record,) = db.merges_open(self.conn)
        upkeep.restore_absorbed(self.conn, record["id"], a.id)
        self.assertEqual(len(db.merges_open(self.conn)), 1)
        upkeep.restore_absorbed(self.conn, record["id"], b.id)
        self.assertEqual(db.merges_open(self.conn), [])

    def test_a_later_merge_that_changed_nothing_cannot_bring_the_older_content_back(self) -> None:
        keep, a, b = self.three_rules()
        first = self.patched_merge(keep.id, a, "before every commit", "before every commit or push")
        self.merge([self.get(keep.id), b], merge_answer(keep.id, [b.id]))
        second = int(db.merges_open(self.conn)[0]["id"])
        upkeep.undo_merge(self.conn, first)
        self.assertEqual(self.get(keep.id).text, keep.text)
        upkeep.undo_merge(self.conn, second)
        self.assertEqual(self.get(keep.id).text, keep.text)
        self.assertEqual(self.get(b.id).status, "unconfirmed")

    def test_a_stale_flag_or_a_status_change_does_not_block_an_undo(self) -> None:
        keep, gone = self.two_rules(status="confirmed")
        self.merge([keep, gone], merge_answer(keep.id, [gone.id], old="before every commit",
                                              new="before every commit or push"))
        (record,) = db.merges_open(self.conn)
        later = self.get(keep.id)
        later.stale_flag = True
        later.status = "confirmed"
        items.put(self.conn, later)
        items.bump(self.conn, keep.id, confirmations=1)
        upkeep.undo_merge(self.conn, record["id"])
        undone = self.get(keep.id)
        self.assertEqual((undone.text, undone.stale_flag, undone.status, undone.confirmations),
                         (keep.text, True, "confirmed", 1))
        self.assertEqual(self.get(gone.id).status, "confirmed")

    def test_an_upkeep_flag_after_the_merge_does_not_block_an_undo(self) -> None:
        keep, gone = self.two_rules()
        self.merge([keep, gone], merge_answer(keep.id, [gone.id], about="user"))
        old = self.get(keep.id)
        old.stale_flag = True
        items.put(self.conn, old)
        (record,) = db.merges_open(self.conn)
        self.assertEqual(upkeep.undo_merge(self.conn, record["id"]), [gone.id])
        self.assertFalse(self.get(keep.id).user_scope)

    def test_undo_refuses_when_the_kept_item_changed_after_the_merge(self) -> None:
        keep, gone = self.two_rules()
        self.merge([keep, gone], merge_answer(keep.id, [gone.id]))
        edited = self.get(keep.id)
        edited.text = "Run the formatter before every single commit."
        items.put(self.conn, edited)
        (record,) = db.merges_open(self.conn)
        with self.assertRaises(upkeep.MergeChanged):
            upkeep.undo_merge(self.conn, record["id"])
        self.assertEqual(self.get(gone.id).status, "archived")
        self.assertEqual(self.get(keep.id).text, edited.text)
        self.assertEqual(len(db.merges_open(self.conn)), 1)
        upkeep.restore_absorbed(self.conn, record["id"], gone.id)
        alone = self.get(gone.id)
        self.assertEqual((alone.status, alone.replaced_by), ("unconfirmed", None))
        self.assertEqual(db.merges_open(self.conn), [])

    def test_undo_leaves_an_absorbed_item_that_is_no_longer_archived_under_the_kept_one(self) -> None:
        keep, gone = self.two_rules()
        self.merge([keep, gone], merge_answer(keep.id, [gone.id]))
        items.restore(self.conn, gone.id, None)
        (record,) = db.merges_open(self.conn)
        self.assertEqual(upkeep.undo_merge(self.conn, record["id"]), [])

    def test_a_merge_of_a_copy_and_its_original_is_dropped(self) -> None:
        original = self.add("skill", name="release-a-package", repos=["repo-a", "repo-b"])
        copy = self.add("skill", name="release-a-package", repos=["repo-b"],
                        origin_repo="repo-b", forked_from=original.id)
        items.tombstone(self.conn, self.get(original.id), "repo-b")
        third = self.add("skill", name="release-the-package", repos=["repo-c"],
                         origin_repo="repo-c")
        status = self.get(original.id).status
        self.assertNotIn(copy.id, self.shown(self.get(original.id), copy, third))
        self.merge([self.get(original.id), copy, third], merge_answer(copy.id, [original.id]))
        self.assertEqual(self.dropped(), ["unknown-id"])
        self.assertEqual(self.get(original.id).status, status)

    LOCAL = "Build from the vendored checkout"

    def local_copy(self) -> List[items.Item]:
        """A skill of repo-a and repo-b, and repo-b's local copy of it with its own wording."""
        original = self.add("skill", name="release-a-package", repos=["repo-a", "repo-b"])
        copy = self.add("skill", name="release-a-package", repos=["repo-b"], origin_repo="repo-b",
                        forked_from=original.id,
                        body=BODY.replace("Build from a clean checkout", self.LOCAL))
        items.tombstone(self.conn, self.get(original.id), "repo-b")
        return [self.get(original.id), copy]

    def grouped(self, a: items.Item, b: items.Item) -> bool:
        return any(a.id in g and b.id in g for g in upkeep.merge_groups(self.conn, Config()))

    def shown(self, *group: items.Item) -> List[str]:
        """The ids the prompt of a merge job naming these items shows the model."""
        return [i.id for i in upkeep.prepare_merge(self.conn, self.job(*group))[0]]

    def test_a_skill_that_absorbed_a_local_copy_never_merges_with_its_original(self) -> None:
        original, copy = self.local_copy()
        survivor = self.add("skill", name="ship-library-builds", repos=["repo-b"],
                            origin_repo="repo-b")
        self.merge([survivor, copy], merge_answer(survivor.id, [copy.id],
                                                  old="Build from a clean checkout",
                                                  new=self.LOCAL))
        self.assertIn(self.LOCAL, self.get(survivor.id).body)
        self.assertFalse(self.grouped(survivor, original))
        self.forget_judgments()
        self.assertEqual(self.shown(self.get(survivor.id), original), [])
        self.merge([self.get(survivor.id), original], merge_answer(survivor.id, [original.id]))
        self.assertEqual([i.id for i in items.in_scope(self.conn, "repo-a", "skill")],
                         [original.id])
        (record,) = db.merges_open(self.conn)
        upkeep.restore_absorbed(self.conn, record["id"], copy.id)  # the wording stays
        self.forget_judgments()
        self.assertEqual(self.shown(self.get(survivor.id), original), [])
        self.merge([self.get(survivor.id), original], merge_answer(survivor.id, [original.id]))
        self.assertEqual(self.get(original.id).status, "unconfirmed")

    def test_a_skill_that_absorbed_the_original_never_merges_with_its_local_copy(self) -> None:
        original, copy = self.local_copy()
        survivor = self.add("skill", name="ship-library-builds", repos=["repo-a"])
        self.merge([survivor, original], merge_answer(survivor.id, [original.id]))
        self.assertEqual(self.get(original.id).status, "archived")
        self.assertFalse(self.grouped(self.get(survivor.id), copy))
        self.assertEqual(self.shown(self.get(survivor.id), copy), [])
        self.merge([self.get(survivor.id), copy], merge_answer(survivor.id, [copy.id]))
        self.assertIn(self.get(copy.id).status, items.LIVE)

    def survivor_of(self, copy: items.Item) -> items.Item:
        """A repo-b skill that took the local copy's wording in through a merge."""
        survivor = self.add("skill", name="ship-library-builds", repos=["repo-b"],
                            origin_repo="repo-b")
        self.merge([survivor, copy], merge_answer(survivor.id, [copy.id],
                                                  old="Build from a clean checkout",
                                                  new=self.LOCAL))
        self.forget_judgments()
        survivor = self.get(survivor.id)
        self.assertIn(self.LOCAL, survivor.body)
        return survivor

    def test_a_copy_of_a_survivor_never_merges_with_the_original_of_its_wording(self) -> None:
        original, copy = self.local_copy()
        survivor = self.survivor_of(copy)
        survivor.repos = ["repo-a", "repo-b"]  # shared into repo-a, which then edits it
        items.put(self.conn, survivor)
        second = self.add("skill", name=survivor.name, repos=["repo-a"], body=survivor.body,
                          forked_from=survivor.id)
        items.tombstone(self.conn, self.get(survivor.id), "repo-a")
        self.assertFalse(self.grouped(second, original))
        self.merge([second, original], merge_answer(second.id, [original.id]))
        self.assertEqual(self.dropped(), ["copy-pair"])
        self.assertIn(self.get(original.id).status, items.LIVE)

    def test_a_local_copys_wording_never_reaches_another_repository_through_a_merge(self) -> None:
        original, copy = self.local_copy()
        both = self.add("skill", name="publish-a-library", repos=["repo-a", "repo-b"])
        other = self.add("skill", name="cut-a-release", repos=["repo-a"])
        self.assertNotIn(copy.id, self.shown(both, copy, other))
        self.merge([both, copy, other], merge_answer(both.id, [copy.id, other.id],
                                                     old="Build from a clean checkout",
                                                     new=self.LOCAL))
        survivor = self.survivor_of(copy)
        items.set_status(self.conn, original.id, "archived")  # it would take `other` first
        self.assertFalse(self.grouped(survivor, other))
        self.assertEqual(self.shown(survivor, other), [])
        for keep, gone in ((survivor, other), (other, survivor)):
            self.forget_judgments()
            self.merge([self.get(survivor.id), other], merge_answer(keep.id, [gone.id]))
        self.assertIn(self.get(other.id).status, items.LIVE)
        self.assertFalse([i.id for i in items.in_scope(self.conn, "repo-a", "skill")
                          if self.LOCAL in i.body])

    def test_a_skill_holding_a_local_copys_wording_is_never_promoted(self) -> None:
        _original, copy = self.local_copy()
        survivor = self.survivor_of(copy)
        twin = self.add("skill", name="publish-a-library", repos=["repo-b"],
                        origin_repo="repo-c")
        self.merge([survivor, twin], merge_answer(survivor.id, [twin.id], about="user"))
        self.assertEqual(self.dropped(), ["fork-scope"])
        self.assertFalse(self.get(survivor.id).user_scope)

    def test_a_prompt_that_showed_a_local_copy_never_leads_to_a_promotion(self) -> None:
        _original, copy = self.local_copy()
        mine = self.add("skill", name="ship-library-builds", repos=["repo-b"],
                        origin_repo="repo-c")
        theirs = self.add("skill", name="publish-library-builds", repos=["repo-b"],
                          origin_repo="repo-b")
        for patch in ({"old": "Build from a clean checkout", "new": self.LOCAL}, {}):
            self.forget_judgments()  # the new text copies the shown copy's, or there is none
            self.merge([copy, mine, theirs],
                       merge_answer(mine.id, [theirs.id], about="user", **patch))
        self.assertEqual(self.dropped(), ["fork-scope"] * 2)
        self.assertFalse(self.get(mine.id).user_scope)
        self.assertIn(self.get(theirs.id).status, items.LIVE)

    def test_a_group_job_whose_items_spread_past_a_local_copy_is_grouped_again(self) -> None:
        original, copy = self.local_copy()
        items.set_status(self.conn, original.id, "archived")  # it would take one of them first
        mine = self.add("skill", name="ship-library-builds", repos=["repo-b"])
        theirs = self.add("skill", name="publish-library-builds", repos=["repo-b"],
                          origin_repo="repo-b")
        self.assertIn(sorted([copy.id, mine.id, theirs.id]),  # what upkeep queues
                      upkeep.merge_groups(self.conn, Config()))
        for item in (mine, theirs):
            items.add_repo(self.conn, item.id, "repo-a")  # shared before the job runs
        self.merge([copy, mine, theirs], merge_answer(mine.id, [theirs.id]))
        self.assertNotIn(self.LOCAL, self.runner.calls[0]["prompt"])
        self.assertEqual(self.get(theirs.id).replaced_by, mine.id)

    def test_a_patch_never_copies_a_shown_local_copy_it_does_not_absorb(self) -> None:
        original, copy = self.local_copy()
        items.set_status(self.conn, original.id, "archived")  # it would take one of them first
        mine = self.add("skill", name="ship-library-builds", repos=["repo-b"],
                        origin_repo="repo-b")
        theirs = self.add("skill", name="publish-library-builds", repos=["repo-b"],
                          origin_repo="repo-b")
        self.assertIn(sorted([copy.id, mine.id, theirs.id]),  # what upkeep queues
                      upkeep.merge_groups(self.conn, Config()))
        self.merge([copy, mine, theirs], merge_answer(mine.id, [theirs.id],
                                                      old="Build from a clean checkout",
                                                      new=self.LOCAL))
        self.assertEqual(self.dropped(), ["fork-scope"])
        later = self.add("skill", name="ship-library-build")  # learned in repo-a since
        self.merge([self.get(mine.id), later], merge_answer(mine.id, [later.id]))
        self.assertEqual(self.get(later.id).replaced_by, mine.id)
        self.assertFalse([i.id for i in items.in_scope(self.conn, "repo-a", "skill")
                          if self.LOCAL in i.body])

    def test_a_patch_never_puts_a_shown_originals_wording_over_its_local_copy(self) -> None:
        original = self.add("skill", name="release-a-package", repos=[])  # each repo copied it
        copy = self.add("skill", name="release-a-package", repos=["repo-b"], origin_repo="repo-b",
                        forked_from=original.id,
                        body=BODY.replace("Build from a clean checkout", self.LOCAL))
        other = self.add("skill", name="cut-a-release", repos=["repo-b"], origin_repo="repo-b")
        self.merge([copy, original, other], merge_answer(copy.id, [other.id], old=self.LOCAL,
                                                         new="Build from a clean checkout"))
        self.assertEqual(self.dropped(), ["fork-scope"])
        self.assertIn(self.LOCAL, self.get(copy.id).body)
        # The kept item takes the copy in after the plan: the lineage is read again to apply.
        survivor = self.add("skill", name="ship-library-builds", repos=["repo-b"],
                            origin_repo="repo-b")
        patch = merge_answer(survivor.id, [other.id], old="Build from a clean checkout",
                             new="Build from the tagged checkout")
        with self.assertRaises(items.Conflict):
            self.merge_racing([survivor, original, other], patch,
                              [survivor, copy], merge_answer(survivor.id, [copy.id]))
        self.assertNotIn("tagged checkout", self.get(survivor.id).body)
        self.assertIn(self.get(other.id).status, items.LIVE)

    def merge_racing(self, group: List[items.Item], answer: Any,
                     other_group: List[items.Item], other_answer: Any) -> None:
        """`merge`, with another merge recorded after its plan and before it is applied."""
        real = upkeep._plan
        raced = []  # type: List[bool]

        def plan_then_race(*args: Any) -> Any:
            found = real(*args)
            if not raced:
                raced.append(True)
                self.merge(other_group, other_answer)
            return found

        with mock.patch.object(upkeep, "_plan", plan_then_race):
            self.merge(group, answer)

    def test_a_merge_recorded_since_the_plan_that_keeps_its_items_apart_stops_it(self) -> None:
        original = self.add("skill", name="release-a-package", repos=[])  # each repo copied it
        copy = self.add("skill", name="release-a-package", repos=["repo-b"], origin_repo="repo-b",
                        forked_from=original.id,
                        body=BODY.replace("Build from a clean checkout", self.LOCAL))
        survivor = self.add("skill", name="ship-library-builds", repos=["repo-b"],
                            origin_repo="repo-b")
        patch = merge_answer(survivor.id, [copy.id], old="Build from a clean checkout",
                             new=self.LOCAL)
        with self.assertRaises(items.Conflict):
            self.merge_racing([survivor, copy], patch,
                              [survivor, original], merge_answer(survivor.id, [original.id]))
        self.assertNotIn(self.LOCAL, self.get(survivor.id).body)
        self.assertIn(self.get(copy.id).status, items.LIVE)
        self.merge([self.get(survivor.id), copy], patch)
        self.assertEqual(self.dropped(), ["copy-pair"])

    def test_a_merge_recorded_since_the_plan_that_confines_its_result_stops_it(self) -> None:
        _original, copy = self.local_copy()
        survivor = self.add("skill", name="ship-library-builds", repos=["repo-b"],
                            origin_repo="repo-b")
        other = self.add("skill", name="cut-a-release", repos=["repo-a"])
        with self.assertRaises(items.Conflict):
            self.merge_racing([survivor, other], merge_answer(survivor.id, [other.id]),
                              [survivor, copy], merge_answer(survivor.id, [copy.id]))
        self.assertEqual(self.get(survivor.id).repos, ["repo-b"])
        self.assertIn(self.get(other.id).status, items.LIVE)
        self.assertEqual(self.shown(self.get(survivor.id), other), [])  # the retry asks nothing

    def test_a_shown_item_taking_a_local_copy_in_since_the_plan_stops_a_patch(self) -> None:
        mine = self.add("skill", name="ship-library-builds", repos=["repo-b"],
                        origin_repo="repo-c")
        theirs = self.add("skill", name="publish-library-builds", repos=["repo-b"],
                          origin_repo="repo-b")
        before = self.state(mine.id)
        patch = merge_answer(mine.id, [theirs.id], old="Build from a clean checkout",
                             new="Build from the tagged checkout")
        promotion = merge_answer(mine.id, [theirs.id], about="user")
        for name, answer in (("cut-a-release", patch), ("tag-a-release", promotion)):
            _original, copy = self.local_copy()
            other = self.add("skill", name=name, repos=["repo-b"], origin_repo="repo-b")
            with self.assertRaises(items.Conflict):
                self.merge_racing([mine, theirs, other], answer,
                                  [other, copy], merge_answer(other.id, [copy.id]))
            self.assertEqual(self.state(mine.id), before)
            self.merge([mine, theirs, self.get(other.id)], answer)  # the retry
        self.assertEqual(self.dropped(), ["fork-scope"] * 2)
        self.assertEqual(self.state(mine.id), before)

    def test_an_edit_undone_by_a_later_merge_blocks_undoing_the_earlier_one(self) -> None:
        keep, a, b = self.three_rules()
        first = self.patched_merge(keep.id, a, "before every commit", "before every commit or push")
        merged = self.get(keep.id).text
        edited = self.get(keep.id)
        edited.text = merged.replace("or push", "or pull")
        items.put(self.conn, edited)
        second = self.patched_merge(keep.id, b, "or pull", "or push")
        self.assertEqual(self.get(keep.id).text, merged)
        def saved() -> Any:
            row = db.merge_get(self.conn, second)
            assert row is not None
            return row["keep_before"]

        before = saved()
        with self.assertRaises(upkeep.MergeChanged):
            upkeep.undo_merge(self.conn, first)
        self.assertEqual((self.get(keep.id).text, self.get(a.id).status), (merged, "archived"))
        self.assertEqual(saved(), before)
        upkeep.undo_merge(self.conn, second)
        self.assertEqual(self.get(keep.id).text, edited.text)

    def test_merge_scope_and_requirements(self) -> None:
        a = self.add("skill", name="release-one", repos=["repo-a"], requirements=["t:1", "t:2"])
        b = self.add("skill", name="release-two", repos=["repo-b"], requirements=["t:2", "t:3"])
        self.merge([a, b], merge_answer(a.id, [b.id]))
        merged = self.get(a.id)
        self.assertEqual(sorted(merged.repos), ["repo-a", "repo-b"])
        self.assertEqual(merged.requirements, ["t:2"])
        self.assertFalse(merged.user_scope)

    def test_skill_is_promoted_only_with_about_user_and_two_repositories(self) -> None:
        one = self.add("skill", name="release-one", repos=["repo-a"])
        two = self.add("skill", name="release-two", repos=["repo-a"])
        self.merge([one, two], merge_answer(one.id, [two.id], about="user"))
        self.assertFalse(self.get(one.id).user_scope)
        a = self.add("skill", name="deploy-one", repos=["repo-a"])
        b = self.add("skill", name="deploy-two", repos=["repo-b"], origin_repo="repo-b")
        self.merge([a, b], merge_answer(a.id, [b.id], about="repo"))
        self.assertFalse(self.get(a.id).user_scope)
        c = self.add("skill", name="ship-one", repos=["repo-a"])
        d = self.add("skill", name="ship-two", repos=["repo-b"], origin_repo="repo-b")
        self.merge([c, d], merge_answer(c.id, [d.id], about="user"))
        promoted = self.get(c.id)
        self.assertTrue(promoted.user_scope)
        self.assertEqual(promoted.status, "unconfirmed")

    def test_promotion_needs_two_distinct_origins_and_no_tie_or_tag(self) -> None:
        cases = {"one origin": dict(second=dict(origin_repo="repo-a")),
                 "tied": dict(first=dict(tied_to="other-skill"), second=dict(tied_to="other-skill")),
                 "tagged": dict(first=dict(requirements=["tool:x"]),
                                second=dict(requirements=["tool:x"]))}
        for name, kw in cases.items():
            with self.subTest(case=name):
                first = self.add("rule", text="Run the formatter before every commit.",
                                 **kw.get("first", {}))
                second = self.add("rule", text="Run the formatter before each commit.",
                                  **dict({"origin_repo": "repo-b"}, **kw.get("second", {})))
                self.merge([first, second], merge_answer(first.id, [second.id], about="user"))
                self.assertEqual(self.get(second.id).status, "archived")
                self.assertFalse(self.get(first.id).user_scope)

    def test_a_skill_that_requires_a_stack_tag_is_never_promoted(self) -> None:
        for tag, promoted in (("tool:x", False), ("os:linux", True)):
            with self.subTest(tag=tag):
                a = self.add("skill", name="ship-" + tag[:2], requirements=[tag])
                b = self.add("skill", name="ship-" + tag[:2] + "-too", repos=["repo-b"],
                             origin_repo="repo-b", requirements=[tag])
                self.merge([a, b], merge_answer(a.id, [b.id], about="user"))
                self.assertEqual(self.get(a.id).user_scope, promoted)

    def test_a_repository_keeper_never_inherits_user_scope_from_a_member(self) -> None:
        mine = self.add("skill", name="deploy-check", requirements=["os:linux", "tool:hardhat"])
        wide = self.add("skill", name="deploy-checks", repos=[], user_scope=True,
                        origin_repo="repo-b", requirements=["os:linux"])
        for about in ("repo", "user"):
            with self.subTest(about=about):
                self.forget_judgments()
                self.merge([mine, wide], merge_answer(mine.id, [wide.id], about=about))
                self.assertFalse(self.get(mine.id).user_scope)
                self.assertIn(self.get(wide.id).status, items.LIVE)
                self.assertIn("scope-widened", self.dropped())

    def test_a_merged_skill_never_takes_a_name_or_room_a_destination_lacks(self) -> None:
        cfg = dataclasses.replace(Config(), max_skills_per_repo=2)
        for case in ("name", "cap"):
            with self.subTest(case=case):
                repo_b, repo_c = self.repo("repo-b-" + case), self.repo("repo-c-" + case)
                keep = self.add("skill", name="build-check-" + case)
                gone = self.add("skill", name="verify-build-" + case, repos=[repo_b],
                                origin_repo=repo_b)
                if case == "name":
                    self.add("skill", name="build-check-" + case, repos=[repo_b],
                             origin_repo=repo_b)
                else:  # a promotion reaches repo_c, which is full
                    for n in ("one", "two"):
                        self.add("skill", name="zebra-%s-%s" % (n, case), repos=[repo_c],
                                 origin_repo=repo_c)
                deps = self.deps(merge_answer(keep.id, [gone.id], about="user"))
                deps.cfg = cfg
                upkeep.process_merge(self.job(keep, gone), deps)
                self.assertEqual(self.get(gone.id).status, "unconfirmed")
                self.assertIn("name-taken" if case == "name" else "skill-cap", self.dropped())

    def test_a_lesson_removed_after_the_plan_is_not_published(self) -> None:
        keep, gone = self.two_rules()
        real = upkeep._plan

        def removed_meanwhile(*args: Any) -> Any:
            found = real(*args)
            dead = self.add("rule", repos=["repo-a"], text=keep.text)
            items.tombstone(self.conn, dead, "repo-a")
            return found

        with mock.patch.object(upkeep, "_plan", removed_meanwhile):
            with self.assertRaises(items.Conflict):
                self.merge([keep, gone], merge_answer(keep.id, [gone.id]))
        self.assertEqual(self.get(gone.id).status, "unconfirmed")

    def test_a_merge_drops_when_the_kept_skill_would_lose_a_supporting_file(self) -> None:
        cases = {"other content": ({"a.md": "x"}, {"a.md": "y"}, False),
                 "missing file": ({"a.md": "x"}, {"b.md": "z"}, False),
                 "kept has them": ({"a.md": "x", "b.md": "z"}, {"b.md": "z"}, True),
                 "nothing to lose": ({"a.md": "x"}, {}, True)}
        for name, (kept_files, other_files, merges) in cases.items():
            with self.subTest(case=name):
                keep = self.add("skill", name="release-" + name.split()[0], files=kept_files)
                gone = self.add("skill", name="deploy-" + name.split()[0], files=other_files)
                self.merge([keep, gone], merge_answer(keep.id, [gone.id]))
                self.assertEqual(self.get(gone.id).status == "archived", merges)
                if not merges:
                    self.assertIn("files-differ", self.dropped())

    def test_rule_is_promoted_when_about_user(self) -> None:
        keep, gone = self.two_rules()
        self.merge([keep, gone], merge_answer(keep.id, [gone.id], about="user"))
        self.assertTrue(self.get(keep.id).user_scope)

    def test_evidence_and_counters_stay_with_the_item_that_earned_them(self) -> None:
        keep = self.add("skill", name="release-one", last_loaded=None)
        gone = self.add("skill", name="release-two")
        items.add_evidence(self.conn, gone.id, items.Evidence("s1", "ref-1", "quote text", NOW))
        items.bump(self.conn, gone.id, confirmations=2, contradictions=1)
        items.record_load(self.conn, gone.id, NOW - DAY)
        self.merge([keep, self.get(gone.id)], merge_answer(keep.id, [gone.id]))
        merged = self.get(keep.id)
        self.assertEqual((merged.evidence_count, merged.confirmations, merged.contradictions,
                          merged.usage_count), (0, 0, 0, 0))
        self.assertEqual(self.get(gone.id).evidence_count, 1)

    def test_the_kept_item_takes_over_the_latest_load_and_evidence_times(self) -> None:
        keep = self.add("skill", name="release-one", last_loaded=None, last_evidence=0.0)
        gone = self.add("skill", name="release-two")
        items.record_load(self.conn, gone.id, NOW - DAY)
        items.add_evidence(self.conn, gone.id, items.Evidence("s1", "ref-1", None, NOW - 2 * DAY))
        self.merge([keep, self.get(gone.id)], merge_answer(keep.id, [gone.id]))
        merged = self.get(keep.id)
        self.assertEqual((merged.last_loaded, merged.last_evidence), (NOW - DAY, NOW - 2 * DAY))
        self.assertEqual((merged.usage_count, merged.evidence_count), (0, 0))
        self.upkeep()
        self.assertEqual(self.get(keep.id).status, "unconfirmed")

    def test_a_merged_rule_with_recent_evidence_elsewhere_is_not_flagged(self) -> None:
        keep, gone = self.two_rules()
        items.add_evidence(self.conn, gone.id, items.Evidence("s1", "ref-1", None, NOW - DAY))
        self.merge([keep, self.get(gone.id)], merge_answer(keep.id, [gone.id]))
        self.upkeep()
        self.assertFalse(self.get(keep.id).stale_flag)

    def test_rule_patch_replaces_the_text_after_the_usual_checks(self) -> None:
        keep, gone = self.two_rules(status="confirmed")
        self.merge([keep, gone], merge_answer(keep.id, [gone.id], old="before every commit",
                                              new="before every commit or push"))
        merged = self.get(keep.id)
        self.assertEqual(merged.text, "Run the formatter before every commit or push.")
        self.assertEqual(merged.status, "unconfirmed")
        self.assertEqual(self.get(gone.id).status, "archived")

    def test_skill_patch_keeps_the_previous_version_in_the_archive(self) -> None:
        keep = self.add("skill", name="release-one")
        gone = self.add("skill", name="release-two")
        self.merge([keep, gone], merge_answer(keep.id, [gone.id], old="clean checkout",
                                              new="clean checkout of the tag"))
        merged = self.get(keep.id)
        self.assertIn("clean checkout of the tag", merged.body)
        self.assertGreater(merged.version, keep.version)
        self.assertTrue((self.paths.archive / keep.id / str(keep.version) / "SKILL.md").is_file())
        text = (self.paths.skills / keep.id / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("of the tag", text)

    def test_a_result_that_fails_the_checks_is_dropped_and_logged(self) -> None:
        cases = {
            "secret": ("before every commit", "before every commit " + SECRET),
            "too-long": ("Run the formatter", LONG_RULE),
            "old-mismatch": ("not in the rule", "anything"),
            "no-change": ("before every commit", "before every commit"),
        }
        for reason, (old, new) in cases.items():
            with self.subTest(reason=reason):
                keep, gone = self.two_rules()
                self.merge([keep, gone], merge_answer(keep.id, [gone.id], old=old, new=new))
                self.assertEqual(self.get(gone.id).status, "unconfirmed")
                self.assertEqual(self.get(keep.id).text, keep.text)
                self.assertIn(reason, self.dropped())
        self.assertNotIn(SECRET, json.dumps(self.logged("merge-dropped")))

    def test_a_skill_that_breaks_the_form_is_dropped(self) -> None:
        keep = self.add("skill", name="release-one")
        gone = self.add("skill", name="release-two")
        self.merge([keep, gone], merge_answer(keep.id, [gone.id], old="## Verification",
                                              new="## Checking"))
        self.assertEqual(self.get(gone.id).status, "unconfirmed")
        self.assertEqual(self.get(keep.id).body, BODY)

    def test_both_or_neither_of_old_and_new(self) -> None:
        keep, gone = self.two_rules()
        self.merge([keep, gone], merge_answer(keep.id, [gone.id], old="every", new=None))
        self.assertEqual(self.get(gone.id).status, "unconfirmed")
        self.assertTrue(self.dropped())

    def test_ids_must_come_from_the_group_the_prompt_showed(self) -> None:
        keep, gone = self.two_rules()
        outside = self.add("rule", text="Zebras graze on open grassland.")
        stranger = "r-" + "0" * 12
        for answer in (merge_answer(keep.id, [outside.id]), merge_answer(outside.id, [gone.id]),
                       merge_answer(keep.id, [stranger]), merge_answer(keep.id, [keep.id]),
                       merge_answer(keep.id, [gone.id, gone.id])):
            with self.subTest(answer=answer):
                self.forget_judgments()
                self.merge([keep, gone], answer)
                for item in (keep, gone, outside):
                    self.assertIn(self.get(item.id).status, items.LIVE)
        self.assertEqual(len(self.dropped()), 5)

    def test_an_id_is_used_by_one_merge_only(self) -> None:
        a, b, c = (self.add("rule", text="Run the formatter before commit %d." % n)
                   for n in range(3))
        answer = {"merges": [
            {"keep": a.id, "absorb": [b.id], "old": None, "new": None, "about": "repo"},
            {"keep": c.id, "absorb": [b.id], "old": None, "new": None, "about": "repo"}]}
        self.merge([a, b, c], answer)
        self.assertEqual(self.get(b.id).replaced_by, a.id)
        self.assertEqual(self.get(c.id).status, "unconfirmed")

    def test_malformed_answer_raises_and_changes_nothing(self) -> None:
        keep, gone = self.two_rules()
        good = merge_answer(keep.id, [gone.id])["merges"][0]
        for answer in ({"merges": [{"keep": keep.id}]}, {"merges": "none"}, {"extra": []},
                       {"merges": [dict(good, x=1)]}, merge_answer("not an id", [gone.id]),
                       {"merges": [dict(good, new="a\u2028b", old="x")]}):
            with self.subTest(answer=answer):
                with self.assertRaises(SchemaError):
                    self.merge([keep, gone], answer)
        self.assertEqual(self.get(gone.id).status, "unconfirmed")

    def test_a_runner_failure_propagates(self) -> None:
        keep, gone = self.two_rules()
        with self.assertRaises(RuntimeError):
            self.merge([keep, gone], RuntimeError("boom"))

    def racing(self, change: Any, answer: dict) -> Deps:
        """Deps whose model call first changes the store with `change`."""
        class Racing(ScriptedRunner):
            def run(self, prompt: str, *, model: str, effort: str, schema: dict,
                    timeout: float) -> dict:
                change()
                return super().run(prompt, model=model, effort=effort, schema=schema,
                                   timeout=timeout)

        deps = self.deps()
        deps.runner = Racing([answer])
        return deps

    def test_item_changed_during_the_call_raises_conflict_and_writes_nothing(self) -> None:
        keep, gone = self.two_rules()

        def change() -> None:
            changed = self.get(keep.id)
            changed.text = "Format the code before each commit."
            items.put(self.conn, changed)

        deps = self.racing(change, merge_answer(keep.id, [gone.id]))
        with self.assertRaises(items.Conflict):
            upkeep.process_merge(self.job(keep, gone), deps)
        self.assertEqual(self.get(gone.id).status, "unconfirmed")

    def test_item_archived_during_the_call_raises_conflict(self) -> None:
        keep, gone = self.two_rules()
        deps = self.racing(lambda: items.set_status(self.conn, gone.id, "archived"),
                           merge_answer(keep.id, [gone.id]))
        with self.assertRaises(items.Conflict):
            upkeep.process_merge(self.job(keep, gone), deps)
        self.assertEqual(self.get(keep.id).revision, keep.revision)

    def test_fewer_than_two_live_items_call_no_model(self) -> None:
        keep, gone = self.two_rules()
        items.set_status(self.conn, gone.id, "archived")
        deps = self.deps()
        upkeep.process_merge(self.job(keep, gone), deps)
        self.assertEqual(self.runner.calls, [])

    def test_a_group_judged_before_is_not_asked_about_again_until_it_changes(self) -> None:
        keep, gone = self.two_rules()
        self.merge([keep, gone], {"merges": []})
        deps = self.deps()
        upkeep.process_merge(self.job(keep, gone), deps)
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(upkeep.prepare_merge(self.conn, self.job(keep, gone))[1], "already-judged")
        changed = self.get(gone.id)
        changed.text = "Run the formatter before each single commit."
        items.put(self.conn, changed)
        self.assertEqual(upkeep.prepare_merge(self.conn, self.job(keep, changed))[1], "")

    def test_a_judgment_belongs_to_the_group_not_to_the_job_key(self) -> None:
        keep, gone = self.two_rules()
        self.merge([keep, gone], {"merges": []}, key="group:one")
        self.assertEqual(upkeep.prepare_merge(self.conn, self.job(keep, gone, key="group:two"))[1],
                         "already-judged")
        third = self.add("rule", text="Run the formatter before any commit.")
        self.assertEqual(upkeep.prepare_merge(self.conn, self.job(keep, gone, third, key="group:one"))[1],
                         "")

    def test_a_failed_merge_is_not_recorded_as_judged(self) -> None:
        keep, gone = self.two_rules()
        with self.assertRaises(RuntimeError):
            self.merge([keep, gone], RuntimeError("boom"))
        self.assertEqual(upkeep.prepare_merge(self.conn, self.job(keep, gone))[1], "")

    def test_a_budget_job_moves_on_to_the_next_group_once_one_is_judged(self) -> None:
        first = self.two_rules()
        other = [self.add("rule", text="Always write the tests first.", why="y"),
                 self.add("rule", text="Always write the tests first, please.", why="y")]
        job = self.job(key="rules:repo-a", scope="repo-a", reason="rules-over-budget")
        del job.payload["ids"]
        group, _ = upkeep.prepare_merge(self.conn, job)
        self.merge(group, {"merges": []}, key="rules:repo-a", scope="repo-a")
        nxt, _ = upkeep.prepare_merge(self.conn, job)
        self.assertTrue(nxt)
        self.assertFalse({i.id for i in group} & {i.id for i in nxt})
        self.assertEqual({i.id for i in group} | {i.id for i in nxt},
                         {i.id for i in first + other})

    def test_unknown_key_calls_no_model(self) -> None:
        keep, gone = self.two_rules()
        deps = self.deps()
        upkeep.process_merge(self.job(keep, gone, key="other:thing"), deps)
        self.assertEqual(self.runner.calls, [])

    def test_prompt_shows_only_the_group_and_the_schema_is_wired(self) -> None:
        keep, gone = self.two_rules()
        outside = self.add("rule", text="Zebras graze on open grassland.")
        deps = self.deps(merge_answer(keep.id, [gone.id]))
        upkeep.process_merge(self.job(keep, gone), deps)
        (call,) = self.runner.calls
        self.assertIn(keep.id, call["prompt"])
        self.assertNotIn(outside.id, call["prompt"])
        self.assertNotIn("singleLine", json.dumps(call["schema"]))

    def test_budget_job_picks_the_most_similar_items_of_its_scope(self) -> None:
        keep, gone = self.two_rules()
        outside = self.add("rule", repos=["repo-b"], text="Run the formatter before each commit.")
        other = self.add("rule", text="Zebras graze on open grassland.")
        job = self.job(key="rules:repo-a", scope="repo-a", reason="rules-over-budget")
        del job.payload["ids"]
        deps = self.deps(merge_answer(keep.id, [gone.id]))
        upkeep.process_merge(job, deps)
        prompt = self.runner.calls[0]["prompt"]
        self.assertIn(keep.id, prompt)
        self.assertIn(gone.id, prompt)
        self.assertNotIn(outside.id, prompt)
        self.assertNotIn(other.id, prompt)
        self.assertEqual(self.get(gone.id).status, "archived")

    def test_shared_item_is_not_rewritten_for_repositories_the_merge_does_not_cover(self) -> None:
        keep = self.add("rule", repos=["repo-a", "repo-b"],
                        text="Run the formatter before every commit.")
        gone = self.add("rule", repos=["repo-a"], text="Run the formatter before each commit.")
        self.merge([keep, gone], merge_answer(keep.id, [gone.id], old="every", new="any"))
        self.assertEqual(self.get(keep.id).text, keep.text)
        self.assertIn("shared-keep", self.dropped())
        self.forget_judgments()
        self.merge([keep, gone], merge_answer(keep.id, [gone.id]))
        self.assertEqual(sorted(self.get(keep.id).repos), ["repo-a", "repo-b"])
        self.assertEqual(self.get(gone.id).status, "archived")

    def test_merge_does_not_reach_a_repository_the_kept_item_was_removed_from(self) -> None:
        keep = self.add("rule", repos=["repo-b", "repo-a"],
                        text="Run the formatter before every commit.")
        gone = self.add("rule", repos=["repo-a", "repo-b"],
                        text="Run the formatter before each commit.")
        items.tombstone(self.conn, keep, "repo-a")
        self.merge([self.get(keep.id), gone], merge_answer(keep.id, [gone.id]))
        self.assertEqual(self.get(gone.id).status, "unconfirmed")
        self.assertIn("tombstoned-scope", self.dropped())

    def removed_in(self, repo_id: str, **kw: Any) -> None:
        """A lesson with these fields that was removed from one repository."""
        dead = self.add(repos=[repo_id], **kw)
        items.tombstone(self.conn, dead, repo_id)

    def test_a_user_scoped_result_is_checked_against_every_repositorys_tombstones(self) -> None:
        keep, gone = self.two_rules()
        self.repo("repo-c")
        self.removed_in("repo-c", text="Run the formatter before every commit or push.")
        self.merge([keep, gone], merge_answer(keep.id, [gone.id], about="user",
                                              old="before every commit",
                                              new="before every commit or push"))
        self.assertIn("tombstoned", self.dropped())
        self.assertEqual(self.get(gone.id).status, "unconfirmed")
        self.assertFalse(self.get(keep.id).user_scope)

    def test_an_unpatched_promotion_is_checked_too(self) -> None:
        keep, gone = self.two_rules()
        self.repo("repo-c")
        self.removed_in("repo-c", text=keep.text)
        self.merge([keep, gone], merge_answer(keep.id, [gone.id], about="user"))
        self.assertIn("tombstoned", self.dropped())
        self.assertEqual(self.get(gone.id).status, "unconfirmed")

    def test_a_skill_name_removed_elsewhere_blocks_a_promotion(self) -> None:
        keep = self.add("skill", name="release-one", repos=["repo-a"])
        gone = self.add("skill", name="release-two", repos=["repo-b"], origin_repo="repo-b")
        self.repo("repo-c")
        dead = self.add("skill", name="release-one", repos=["repo-c"])
        items.tombstone(self.conn, dead, "repo-c")
        self.merge([keep, gone], merge_answer(keep.id, [gone.id], about="user"))
        self.assertIn("tombstoned", self.dropped())

    def test_a_tombstoned_text_is_not_written_back(self) -> None:
        keep, gone = self.two_rules()
        dead = self.add("rule", text="Run the formatter before every commit or push.")
        items.tombstone(self.conn, dead, None)
        self.merge([keep, gone], merge_answer(keep.id, [gone.id], old="before every commit",
                                              new="before every commit or push"))
        self.assertEqual(self.get(gone.id).status, "unconfirmed")
        self.assertIn("tombstoned", self.dropped())


class CommandTests(UpkeepCase):
    def run_cli(self, *argv: str, env: Optional[Dict[str, str]] = None) -> int:
        self.out = io.StringIO()
        return cli.main(list(argv), env or self.env.env, self.out)

    def test_upkeep_command_runs_it_for_the_account(self) -> None:
        skill = self.add("skill", last_loaded=1.0, created=1.0)
        self.assertEqual(self.run_cli("upkeep", "--account", "default"), 0)
        self.assertEqual(self.get(skill.id).status, "archived")

    def test_account_is_required(self) -> None:
        for argv in (("upkeep",), ("upkeep", "--account"), ("upkeep", "extra", "--account", "x")):
            self.assertEqual(self.run_cli(*argv), 2)

    def test_an_account_key_a_worker_would_refuse_is_refused(self) -> None:
        skill = self.add("skill", last_loaded=1.0, created=1.0)
        self.assertEqual(self.run_cli("upkeep", "--account", "not-absolute"), 1)
        self.assertIn("account-invalid", self.out.getvalue())
        self.assertEqual(self.get(skill.id).status, "unconfirmed")
        self.assertTrue(upkeep.due(self.conn, NOW, 7))

    def test_disabled_does_nothing(self) -> None:
        skill = self.add("skill", last_loaded=1.0, created=1.0)
        env = dict(self.env.env, CLAUDALYST_DISABLE="1")
        self.assertEqual(self.run_cli("upkeep", "--account", "default", env=env), 0)
        self.assertEqual(self.get(skill.id).status, "unconfirmed")


if __name__ == "__main__":
    unittest.main()
