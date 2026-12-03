import unittest
from typing import Any, Dict

from claudalyst import explain, runner
from tests.helpers import temp_env
from tests.test_jobs import make_job


class ExplainTest(unittest.TestCase):
    def test_existing_launcher_has_a_readable_reason(self):
        with temp_env():
            message = explain.reason("launcher-exists")
            self.assertNotIn("launcher-exists", message)
            self.assertIn("~/.local/bin/claudalyst", message)

    def test_recorded_failures_and_unknown_codes(self):
        for name, cls in vars(runner).items():
            if isinstance(cls, type) and issubclass(cls, runner.RunnerError):
                self.assertIn(name, explain.REASONS)
        self.assertIn("new-code", explain.reason("new-code"))

    def test_usage_limit_keeps_its_classification_for_a_generic_cli_subtype(self):
        message = explain.failure("UsageLimitError", "success")
        self.assertIn(explain.reason("UsageLimitError"), message)
        self.assertIn("success", message)

    def test_wait_states_are_distinguishable(self):
        job = make_job("job", not_before=40)
        options = dict(budget_left=1, budget_frees_at=None, earlier=False,
                       cooldown_until=None)  # type: Dict[str, Any]
        states = set()
        for change in ({}, {"cooldown_until": 100}, {"earlier": True},
                       {"budget_left": 0, "budget_frees_at": 50}):
            states.add(explain.job_state(job, None, 1, **dict(options, **change)))
        for wait in ("unfinished", "checkout"):
            job.payload["wait"] = wait
            states.add(explain.job_state(job, None, 1, **options))
        self.assertEqual(len(states), 6)

    def test_partial_run_shows_work_was_dropped(self):
        with temp_env():
            for summary in ({}, {"kind": "segment", "applied": 1}):
                label, style = explain.run_result({"outcome": "done", "reason": "partially-applied",
                                                   "summary": summary})
                self.assertIn("dropped", label.lower())
                self.assertEqual(style, "bad")

    def test_fill_wait_explains_unreadable_settings_without_a_run(self):
        with temp_env():
            job = make_job("job", not_before=40)
            job.payload["wait"] = "config"
            state = explain.job_state(job, None, 1, budget_left=1, budget_frees_at=None,
                                      earlier=False, cooldown_until=None)
            self.assertIn("settings", state.lower())
            self.assertIn(explain.reason("ConfigUnreadable"), state)
            self.assertEqual(explain.reason("config-unreadable"), explain.reason("ConfigUnreadable"))

    def test_kind_alone_does_not_imply_zero_updates(self):
        with temp_env():
            run = {"outcome": "done", "kind": "polish", "summary": {"kind": "polish"}}
            self.assertEqual(explain.run_result(run), explain.run_result({"outcome": "done"}))
            self.assertNotEqual(explain.run_result(run),
                                explain.run_result(dict(run, summary={"applied": 0})))

