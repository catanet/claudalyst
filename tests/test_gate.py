import json
import unittest
from types import SimpleNamespace
from typing import Any, Dict, Optional, cast
from unittest import mock

from claudalyst import gate, identity, transcript
from claudalyst.gate import SegmentStats
from claudalyst.identity import Repo
from claudalyst.transcript import parse
from tests.fixtures.sessions import SessionBuilder
from tests.helpers import temp_env


def make_repo(root="/work/demo", identity="example.com/acme/demo"):
    return Repo(id="r1", kind="remote", identity=identity, root=root, common_dir=None)


def suggestions(n):
    b = SessionBuilder("/work/demo")
    for i in range(n):
        b.suggestion("s%d" % i)
    return b


class Sealed(unittest.TestCase):
    """Runs each test inside a temporary home and store."""

    def setUp(self) -> None:
        cm = temp_env()
        self.te = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)

    def stats_of(self, builder) -> SegmentStats:
        path = builder.write(self.te.home / "s.jsonl")
        return gate.segment_stats(parse(path).events)


class SegmentStatsCase(Sealed):
    def test_counts_by_class(self):
        b = SessionBuilder("/work/demo")
        b.user("first")
        b.queued_and_record("second")
        b.slash("review", "x")
        b.slash("clear")
        b.bash("make", "boom", error=True)
        b.skill("review")
        s = self.stats_of(b)
        self.assertEqual(s.human_turns, 2)
        self.assertEqual(s.typed_turns, 2)
        self.assertEqual(s.slash, 1)  # only the command that loads a skill
        self.assertEqual(s.errors, 1)
        self.assertEqual(s.skill_loads, 2)  # model load + slash load of a non-builtin

    def test_a_slash_command_counts_only_when_it_loads_a_skill(self):
        b = SessionBuilder("/work/demo")
        b.slash("help")
        b.slash("status")
        self.assertEqual(self.stats_of(b).slash, 0)
        b.slash("review", "x")
        self.assertEqual(self.stats_of(b).slash, 1)

    def test_machine_text_is_not_a_human_turn(self):
        b = SessionBuilder("/work/demo")
        b.task_notification("job done")
        b.sdk_prompt("do the thing")
        b.meta("reminder")
        b.skill_body("review")
        b.compact()
        b.sidechain_user("subagent prompt")
        s = self.stats_of(b)
        self.assertEqual((s.human_turns, s.typed_turns, s.slash), (0, 0, 0))

    def test_answer_and_denial_are_human_turns(self):
        b = SessionBuilder("/work/demo")
        b.answer("Which?", "the short one")
        b.reject("Bash", "use make instead")
        s = self.stats_of(b)
        self.assertEqual(s.human_turns, 2)
        self.assertEqual(s.typed_turns, 2)

    def test_accepted_suggestion_is_human_turn_but_not_typed(self):
        # The person accepted it, so it is a turn of theirs; its words are the
        # model's, so it is not typed text.
        b = SessionBuilder("/work/demo")
        b.suggestion("run the tests")
        s = self.stats_of(b)
        self.assertEqual(s.human_turns, 1)
        self.assertEqual(s.typed_turns, 0)

    def test_paste_only_turn_is_not_typed(self):
        b = SessionBuilder("/work/demo")
        b.paste("", "pasted body")
        s = self.stats_of(b)
        self.assertEqual(s.human_turns, 1)
        self.assertEqual(s.typed_turns, 0)

    def test_empty_events(self):
        s = gate.segment_stats([])
        self.assertEqual((s.human_turns, s.typed_turns, s.slash, s.errors, s.skill_loads),
                         (0, 0, 0, 0, 0))


class GateCase(Sealed):
    def test_no_human_turn_is_skipped_even_with_errors(self):
        s = SegmentStats(human_turns=0, typed_turns=0, slash=5, errors=4, skill_loads=3)
        self.assertEqual(gate.gate(s, 3), "no-human-turn")
        self.assertEqual(gate.gate(s, 0), "no-human-turn")

    def test_machine_only_session_is_skipped_end_to_end(self):
        b = SessionBuilder("/work/demo")
        b.task_notification("job done")
        b.sdk_prompt("do the thing")
        b.bash("make", "boom", error=True)
        b.skill("review")
        self.assertEqual(gate.gate(self.stats_of(b), 3), "no-human-turn")

    def test_small_quiet_segment_is_skipped(self):
        s = SegmentStats(human_turns=2, typed_turns=2, slash=0, errors=0, skill_loads=0)
        self.assertEqual(gate.gate(s, 3), "too-small")

    def test_error_or_skill_load_passes(self):
        self.assertIsNone(gate.gate(SegmentStats(2, 2, 0, 1, 0), 3))
        self.assertIsNone(gate.gate(SegmentStats(2, 2, 0, 0, 1), 3))

    def test_three_turns_pass(self):
        self.assertIsNone(gate.gate(SegmentStats(3, 3, 0, 0, 0), 3))
        self.assertIsNone(gate.gate(SegmentStats(5, 5, 0, 0, 0), 3))

    def test_slash_commands_count_toward_the_minimum(self):
        self.assertIsNone(gate.gate(SegmentStats(1, 1, 2, 0, 0), 3))
        self.assertEqual(gate.gate(SegmentStats(1, 1, 1, 0, 0), 3), "too-small")

    def test_threshold_is_the_argument(self):
        s = SegmentStats(2, 2, 0, 0, 0)
        self.assertIsNone(gate.gate(s, 2))
        self.assertEqual(gate.gate(s, 4), "too-small")

    def test_segments_without_typed_text_are_never_screened(self):
        three = self.stats_of(suggestions(3))
        self.assertEqual(three.typed_turns, 0)
        self.assertEqual(gate.gate(three, 3), "no-human-turn")

        b = suggestions(1)
        b.bash("make", "boom", error=True)
        self.assertEqual(gate.gate(self.stats_of(b), 3), "no-human-turn")

        b = SessionBuilder("/work/demo")
        b.paste("", "pasted body")
        b.skill("review")
        self.assertEqual(gate.gate(self.stats_of(b), 3), "no-human-turn")

        b = SessionBuilder("/work/demo")
        b.reject("Bash", "")
        b.skill("review")
        self.assertEqual(gate.gate(self.stats_of(b), 3), "no-human-turn")

    def test_one_typed_turn_among_suggestions_passes_the_first_check(self):
        b = suggestions(2)
        b.user("use make, not the script")
        s = self.stats_of(b)
        self.assertEqual((s.human_turns, s.typed_turns), (3, 1))
        self.assertIsNone(gate.gate(s, 3))
        b = suggestions(1)
        b.user("use make, not the script")
        self.assertEqual(gate.gate(self.stats_of(b), 3), "too-small")
        b.bash("make", "boom", error=True)
        self.assertIsNone(gate.gate(self.stats_of(b), 3))

    def test_end_to_end_three_typed_turns(self):
        b = SessionBuilder("/work/demo")
        for t in ("one", "two", "three"):
            b.user(t)
        self.assertIsNone(gate.gate(self.stats_of(b), 3))


class SkipReasonCase(Sealed):
    def call(self, env=None, path: Optional[str] = "/home/u/.claude/projects/p/s.jsonl", repo=None, paused=False,
             globs=(), agent_id=None):
        return gate.skip_reason(env or {}, path, repo or make_repo(), paused, globs, agent_id)

    def test_nothing_set_runs(self):
        self.assertIsNone(self.call())
        self.assertIsNone(self.call(path=None))

    def test_worker(self):
        self.assertEqual(self.call(env={"CLAUDALYST_WORKER": "1"}), "worker")

    def test_worker_variable_must_be_one(self):
        for v in ("", "0", "false"):
            self.assertIsNone(self.call(env={"CLAUDALYST_WORKER": v}))

    def test_subagent_by_agent_id(self):
        self.assertEqual(self.call(agent_id="a1"), "subagent")
        self.assertIsNone(self.call(agent_id=""))
        self.assertIsNone(self.call(agent_id=None))

    def test_subagent_by_path(self):
        self.assertEqual(self.call(path="/h/.claude/projects/p/sess/subagents/agent-1.jsonl"),
                         "subagent")
        self.assertEqual(self.call(path="C:\\h\\projects\\p\\subagents\\agent-1.jsonl"), "subagent")

    def test_subagents_must_be_a_whole_folder_name(self):
        self.assertIsNone(self.call(path="/h/projects/mysubagents/s.jsonl"))
        self.assertIsNone(self.call(path="/h/projects/p/subagents-notes.jsonl"))
        self.assertIsNone(self.call(path="/h/projects/p/subagent/s.jsonl"))

    def test_single_string_glob_is_one_pattern(self):
        self.assertIsNone(self.call(globs="/other/*"))
        self.assertEqual(self.call(globs="/work/*"), "excluded")
        self.assertIsNone(self.call(globs="   "))

    def test_star_string_is_not_split_into_characters(self):
        # "x*" must not become ["x", "*"], where "*" would exclude everything.
        repo = make_repo(root="/work/demo", identity="")
        self.assertIsNone(self.call(repo=repo, globs="x*"))

    def test_case_folds_where_the_file_system_does(self):
        win = SimpleNamespace(name="nt")
        mac = SimpleNamespace(platform="darwin")
        repo = make_repo(root="C:/work/demo")
        with mock.patch.object(gate, "os", win):
            self.assertEqual(self.call(repo=repo, globs=["C:\\Work\\*"]), "excluded")
        with mock.patch.object(gate, "os", SimpleNamespace(name="posix")), \
                mock.patch.object(gate, "sys", mac):
            self.assertEqual(self.call(repo=repo, globs=["C:/WORK/*"]), "excluded")

    def test_case_matters_elsewhere(self):
        posix = SimpleNamespace(name="posix")
        linux = SimpleNamespace(platform="linux")
        repo = make_repo(root="/work/demo")
        with mock.patch.object(gate, "os", posix), mock.patch.object(gate, "sys", linux):
            self.assertIsNone(self.call(repo=repo, globs=["/Work/*"]))
            self.assertEqual(self.call(repo=repo, globs=["/work/*"]), "excluded")

    def test_paused(self):
        self.assertEqual(self.call(paused=True), "paused")
        self.assertIsNone(self.call(paused=False))

    def test_excluded_by_root_and_identity(self):
        self.assertEqual(self.call(globs=["/work/*"]), "excluded")
        self.assertEqual(self.call(globs=["example.com/acme/*"]), "excluded")
        self.assertEqual(self.call(globs=["/work/demo"]), "excluded")

    def test_not_excluded_when_no_glob_matches(self):
        self.assertIsNone(self.call(globs=["/other/*", "example.com/other/*"]))
        self.assertIsNone(self.call(globs=[]))
        self.assertIsNone(self.call(globs=["/work/dem"]))

    def test_trailing_separators_do_not_defeat_a_match(self):
        self.assertEqual(self.call(globs=["/work/demo/"]), "excluded")
        self.assertEqual(self.call(repo=make_repo(root="/work/demo/"), globs=["/work/demo"]),
                         "excluded")
        self.assertEqual(self.call(repo=make_repo(root="C:\\work\\demo\\"),
                                   globs=["C:/work/demo"]), "excluded")

    def test_blank_glob_matches_nothing(self):
        for blank in ("", " ", "\t", "  \n"):
            self.assertIsNone(self.call(globs=[blank]), repr(blank))
            self.assertIsNone(self.call(repo=make_repo(identity=""), globs=[blank]), repr(blank))
            self.assertIsNone(self.call(repo=make_repo(root="", identity=""), globs=[blank]))

    def test_blank_glob_does_not_hide_a_real_one(self):
        self.assertEqual(self.call(globs=["", "/work/*"]), "excluded")

    def test_glob_with_surrounding_whitespace_still_matches(self):
        self.assertEqual(self.call(globs=["  /work/demo  "]), "excluded")

    def test_repository_without_remote_identity(self):
        repo = Repo(id="r2", kind="path", identity="", root="/work/local", common_dir=None)
        self.assertIsNone(self.call(repo=repo, globs=["example.com/*"]))
        self.assertEqual(self.call(repo=repo, globs=["/work/*"]), "excluded")

    def test_identity_none_is_safe(self):
        repo = Repo(id="r2", kind="path", identity=cast(str, None), root="/work/local", common_dir=None)
        self.assertIsNone(self.call(repo=repo, globs=["example.com/*"]))

    def test_each_reason_alone_and_precedence(self):
        args = dict(env={"CLAUDALYST_WORKER": "1"}, agent_id="a", paused=True, globs=["/work/*"])  # type: Dict[str, Any]
        self.assertEqual(self.call(**args), "worker")
        args["env"] = {}
        self.assertEqual(self.call(**args), "subagent")
        args["agent_id"] = None
        self.assertEqual(self.call(**args), "paused")
        args["paused"] = False
        self.assertEqual(self.call(**args), "excluded")


class RunsExcludedCase(Sealed):
    def session_in(self, folder: str) -> str:
        b = SessionBuilder(folder, "s1")
        b.user("hello")
        return str(b.write(self.te.home / "s1.jsonl"))

    def test_judges_the_folder_the_session_runs_in_and_runs_git_once_per_folder(self):
        folder = str(self.te.home)
        path = self.session_in(folder)
        known = {}  # type: Dict[str, bool]
        with mock.patch.object(gate, "resolve_repo",
                               return_value=make_repo(root=folder)) as resolve:
            self.assertTrue(gate.runs_excluded(path, "s1", [folder], known=known))
            self.assertTrue(gate.runs_excluded(path, "s1", [folder], known=known))
            self.assertFalse(gate.runs_excluded(path, "s1", ["/elsewhere/*"]))
        self.assertEqual(resolve.call_count, 2)

    def test_without_exclude_globs_git_never_runs(self):
        path = self.session_in(str(self.te.home))
        with mock.patch.object(gate, "resolve_repo", side_effect=AssertionError("git ran")):
            for globs in ((), [], "  ", [" "]):
                with self.subTest(globs=globs):
                    self.assertFalse(gate.runs_excluded(path, "s1", globs))

    def test_a_gone_folder_is_judged_by_path_globs_on_it_and_its_parents_without_git(self):
        checkout = self.te.home / "removed" / "proj"
        path = self.session_in(str(checkout / "src"))
        with mock.patch.object(gate, "resolve_repo", side_effect=AssertionError("git ran")):
            self.assertTrue(gate.runs_excluded(path, "s1", [str(checkout)]))
            self.assertFalse(gate.runs_excluded(path, "s1", [str(self.te.home / "kept" / "*")]))

    def test_a_folder_git_tells_no_top_folder_for_is_judged_by_path_globs_on_its_parents(self):
        checkout = self.te.home / "proj"
        folder = str(checkout / "src")
        path = self.session_in(folder)
        (checkout / "src").mkdir(parents=True)
        no_top = identity.resolve_repo(folder, git=lambda *a, **kw: None)  # git failed
        with mock.patch.object(gate, "resolve_repo", return_value=no_top):
            self.assertTrue(gate.runs_excluded(path, "s1", [str(checkout)]))
            self.assertFalse(gate.runs_excluded(path, "s1", [str(self.te.home / "kept" / "*")]))
        own = Repo("r2", "path", folder, folder, folder + "/.git")  # its own repository
        with mock.patch.object(gate, "resolve_repo", return_value=own):
            self.assertFalse(gate.runs_excluded(path, "s1", [str(checkout)]))

    def test_a_repository_git_tells_the_top_folder_of_is_not_judged_by_folders_above_it(self):
        """Git named the top folder but gave nothing more (a slow git, a repository with no
        remote or commit): a glob on a folder above it does not exclude it."""
        above = self.te.home / "private"
        nested = above / "nested"
        nested.mkdir(parents=True)
        path = self.session_in(str(nested))
        repo = identity.resolve_repo(
            str(nested), git=lambda cwd, *a, **kw: str(nested) if "--show-toplevel" in a else None)
        with mock.patch.object(gate, "resolve_repo", return_value=repo):
            self.assertFalse(gate.runs_excluded(path, "s1", [str(above)]))
            self.assertTrue(gate.runs_excluded(path, "s1", [str(nested)]))

    def record(self, folder: str, pad: int = 0) -> str:
        return json.dumps({"type": "user", "cwd": folder, "sessionId": "s1",
                           "pad": "x" * pad}) + "\n"

    def test_records_that_name_no_readable_folder_leave_the_judgment_to_the_caller(self):
        path = self.te.home / "s1.jsonl"
        with mock.patch.multiple(transcript, LINE_MAX=256, HEAD_BYTES=1024), \
                mock.patch.object(gate, "resolve_repo", side_effect=AssertionError("git ran")):
            for body in ('{"type": "summary"}\n', self.record("/gone", pad=512)):
                with self.subTest(body=body[:40]):
                    path.write_text(body, encoding="utf-8")
                    self.assertFalse(gate.runs_excluded(str(path), "s1", ["*"]))

    def test_a_tail_that_names_no_readable_folder_is_judged_by_the_first_folder_named(self):
        """Newest records each too long to read, together filling the window read for them
        (large tool results, say): the folder the first records name decides; a readable newest
        folder decides over it."""
        first = str(self.te.home / "excluded" / "proj")
        later = str(self.te.home / "included" / "proj")
        path = self.te.home / "s1.jsonl"
        with mock.patch.multiple(transcript, LINE_MAX=256, HEAD_BYTES=1024), \
                mock.patch.object(gate, "resolve_repo", side_effect=AssertionError("git ran")):
            path.write_text(self.record(first) + self.record(later, pad=600) * 2,
                            encoding="utf-8")
            self.assertTrue(gate.runs_excluded(str(path), "s1", [first]))
            self.assertFalse(gate.runs_excluded(str(path), "s1", [later]))
            with open(str(path), "a", encoding="utf-8") as handle:
                handle.write(self.record(later))
            self.assertFalse(gate.runs_excluded(str(path), "s1", [first]))
            self.assertTrue(gate.runs_excluded(str(path), "s1", [later]))


if __name__ == "__main__":
    unittest.main()
