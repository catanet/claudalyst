"""Shared case and helpers for the worker tests."""

import json
import os
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from claudalyst import jobs, transcript, worker
from claudalyst.config import Config
from claudalyst.identity import resolve_repo
from tests.fixtures.sessions import control_correction
from tests.helpers import fake_repo, stub_env, temp_env


ACCOUNT = "default"
SCREEN_EMPTY = {"candidates": [], "purpose": None}
SPAWNED = {"CLAUDALYST_WORKER": "1"}  # the mark a worker the hook starts carries


class WorkerCase(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.paths = self.env.paths
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)
        self.proj = fake_repo(self.env.home / "proj", remote="https://example.test/org/proj.git")
        self.repo = resolve_repo(str(self.proj))
        builder, _quote = control_correction(str(self.proj))
        self.builder = builder
        self.transcript = builder.write(self.env.home / "session.jsonl")
        self.size = transcript.complete_size(self.transcript)
        # Every worker run is sealed: PATH holds only the stub, which answers "malformed".
        self.sealed, self.sealed_log = stub_env(self.env.env, "malformed")

    # ------------------------------------------------------------ helpers

    def enqueue(self, job_id="job-1", created=10.0, **kw) -> str:
        values = dict(id=job_id, kind="segment", account=ACCOUNT, cwd=str(self.proj),
                      repo_id=self.repo.id, env_tag="os:linux",
                      session_id=self.builder.session_id,
                      transcript_path=str(self.transcript), start_offset=0,
                      end_offset=self.size, created=created)  # type: Dict[str, Any]
        values.update(kw)
        jobs.enqueue(self.paths, jobs.Job(**values))
        return job_id

    def pending(self) -> List[Dict[str, Any]]:
        return [json.loads(p.read_text(encoding="utf-8"))
                for p in sorted(self.paths.jobs_pending.glob("*.json"))]

    def running(self) -> List[Path]:
        return list(self.paths.jobs_running.glob("*.json"))

    def run_row(self, job_id: str):
        return self.conn.execute("SELECT * FROM runs WHERE job_id = ?", (job_id,)).fetchone()

    def log_records(self) -> List[Dict[str, Any]]:
        path = self.paths.logs / "claudalyst.log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def events(self, name: str) -> List[Dict[str, Any]]:
        return [r for r in self.log_records() if r["event"] == name]

    def stub(self, mode: str, answers: Optional[list] = None):
        env, log = stub_env(self.env.env, mode, answers)
        return env, log

    @staticmethod
    def stub_calls(log: Path) -> List[Dict[str, Any]]:
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

    def work(self, env=None, runner=None, clock: Callable[[], float] = time.time,
             cfg: Optional[Config] = None, account: str = ACCOUNT) -> int:
        return worker.run_worker(self.paths, env if env is not None else self.sealed, account,
                                 runner=runner, clock=clock, cfg=cfg)

    def claim(self, now: float = 1e12) -> jobs.Claimed:
        c = jobs.claim(self.paths, ACCOUNT, now)
        assert c is not None
        return c

    def later(self, seconds: float) -> Callable[[], float]:
        return lambda: time.time() + seconds


def can_link(folder: Path) -> bool:
    """True when a symbolic link can be made in folder (not every platform or user may)."""
    probe = folder / "link-probe"
    try:
        os.symlink(str(folder), str(probe))
    except (OSError, NotImplementedError, AttributeError):
        return False
    probe.unlink()
    return True
