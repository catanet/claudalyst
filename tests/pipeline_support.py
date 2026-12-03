"""Shared case and answer builders for the pipeline tests."""

import json
import unittest
from pathlib import Path
from typing import Any, Dict

from claudalyst import db, items, pipeline, transcript
from claudalyst.condense import condense
from claudalyst.config import Config, Limits
from claudalyst.identity import resolve_repo
from claudalyst.jobs import Job
from claudalyst.schemas import TRIGGER_SCHEMA, WRITE_SCHEMA
from tests.fixtures.sessions import CORRECTION, SessionBuilder, control_correction
from tests.helpers import ScriptedRunner, fake_repo, temp_env
from tests.test_trigger import requests_in


REMOTE = "https://example.test/org/proj.git"
RULE = "Use pathlib for every file path, because the project avoids os.path."
LONG_RULE = " ".join(["word"] * 30) + " because it is long."
OLD_RULE = "Use os.path.join to build file paths, because it is portable."
CANARY = "zq7canary"


def secret_text():
    return "token is sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2M3"


def screen_answer(*candidates, purpose=None):
    return {"candidates": list(candidates), "purpose": purpose}


def candidate(quote, evidence, title="Use pathlib", lesson="Use pathlib for file paths.",
              why="The person corrected it.", type="correction"):
    return {"type": type, "title": title, "lesson": lesson, "evidence": list(evidence),
            "quote": quote, "why": why}


def create_op(candidate=0, text=RULE, why="the project avoids os.path", about="repo"):
    return {"op": "create_rule", "title": "Check first", "description": "Verify a change before sharing it.",
            "candidate": candidate, "text": text, "why": why, "about": about}


def write_answer(*operations, skipped=()):
    return {"operations": list(operations), "skipped": list(skipped)}


class PipelineCase(unittest.TestCase):
    def setUp(self):
        cm = temp_env()
        self.env = cm.__enter__()
        self.addCleanup(cm.__exit__, None, None, None)
        self.conn = self.env.conn()
        self.addCleanup(self.conn.close)
        self.proj = fake_repo(self.env.home / "proj", remote=REMOTE)
        self.repo = resolve_repo(str(self.proj))
        self.folder = self.env.home / "transcripts"
        self.folder.mkdir()
        self.materialized = []

    # ------------------------------------------------------------ helpers

    def deps(self, answers, cfg=None):
        self.runner = ScriptedRunner(answers)
        if cfg and cfg.exclude_globs:
            self.env.paths.config.write_text(json.dumps({"exclude_globs": cfg.exclude_globs}),
                                             encoding="utf-8")
        return pipeline.Deps(paths=self.env.paths, conn=self.conn, cfg=cfg or Config(),
                             runner=self.runner, clock=lambda: 1000.0, home=str(self.env.home),
                             materialize=self.materialized.append)

    def session(self, builder, name="session.jsonl"):
        path = builder.write(self.folder / name)
        return path

    def job(self, builder, path, start=0, end=None, **kw):
        size = transcript.complete_size(path) if Path(path).exists() else 0
        values = dict(id="job-1", kind="segment", account="default", cwd=str(self.proj),
                      repo_id=self.repo.id, env_tag="os:linux", session_id=builder.session_id,
                      transcript_path=str(path), start_offset=start,
                      end_offset=size if end is None else end)  # type: Dict[str, Any]
        values.update(kw)
        return Job(**values)

    def line_of(self, path, text, segment=0, limits=None):
        segments = transcript.split_at_compactions(transcript.parse(path).events)
        c = condense(segments[segment], str(self.proj), str(self.env.home), limits or Limits())
        for n, typed in c.user_lines.items():
            if typed == text:
                return n
        raise AssertionError("no user line with that text")

    def item(self, item_id):
        stored = items.get(self.conn, item_id)
        assert stored is not None
        return stored

    def repo_row(self):
        row = db.repo_get(self.conn, self.repo.id)
        assert row is not None
        return row

    def existing_rule(self, text=OLD_RULE, status="confirmed"):
        item = items.Item(id=items.new_id("rule"), kind="rule", status=status, user_scope=False,
                          repos=[self.repo.id], requirements=[], origin_repo=self.repo.id,
                          text=text, why="portable")
        items.put(self.conn, item)
        return item

    def rules(self):
        return items.in_scope(self.conn, self.repo.id, kind="rule")

    def all_items(self):
        return [r["id"] for r in self.conn.execute("SELECT id FROM items").fetchall()]

    def ledger_offset(self, builder):
        return db.ledger_get(self.conn, builder.session_id).offset

    def ledger_rows(self):
        return self.conn.execute("SELECT COUNT(*) AS n FROM ledger").fetchone()["n"]

    def log_records(self):
        path = self.env.paths.logs / "claudalyst.log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def log_text(self):
        path = self.env.paths.logs / "claudalyst.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def store_bytes(self):
        return b"\n".join(p.read_bytes() for p in sorted(self.env.paths.root.rglob("*"))
                          if p.is_file())

    def correction_run(self, answers, cfg=None):
        """control_correction through process_job; returns (builder, path, job, deps, results)."""
        builder, quote = control_correction(str(self.proj))
        path = self.session(builder)
        deps = self.deps(answers, cfg)
        job = self.job(builder, path)
        return builder, path, job, deps, quote

    def segments(self, count):
        """A session of `count` compaction-separated segments, one correction each."""
        builder = SessionBuilder(str(self.proj))
        texts = []
        for k in range(count):
            if k:
                builder.compact()
            builder.user("write helper number %d that lists the files" % k)
            builder.say("Done.")
            texts.append("Please keep helper %d small and focused on one task." % k)
            builder.user(texts[k])
            builder.say("Understood.")
            builder.user("good, thanks, now add a test for it %d" % k)
            builder.say("Added.")
        path = self.session(builder)
        return builder, path, self.job(builder, path), texts

    def segment_answers(self, path, texts, k):
        rule = "Keep helper %d small, because small helpers are easier to review." % k
        return [screen_answer(candidate(texts[k], [self.line_of(path, texts[k], k)])),
                write_answer(create_op(text=rule))]

    def screen_for(self, path, quote=CORRECTION):
        n = self.line_of(path, CORRECTION)
        return screen_answer(candidate(quote, [n]))


class PausingRunner(ScriptedRunner):
    """A ScriptedRunner that pauses the repository while it is asked with `schema` (the
    writer's by default)."""

    def __init__(self, answers, pause, schema=WRITE_SCHEMA):
        super().__init__(answers)
        self.pause = pause
        self.schema = schema

    def run(self, prompt, *, model, effort, schema, timeout):
        if schema is self.schema:
            self.pause()
        return super().run(prompt, model=model, effort=effort, schema=schema, timeout=timeout)


SKILL_NAME = "release-a-package"
SKILL_DESCRIPTION = "Use when publishing a package to its registry"
SKILL_BODY = ("## When to use\nWhen a package is ready to be published.\n\n"
              "## Steps\n1. Build from a clean checkout, because stale output hides errors.\n"
              "2. Publish with the release tag, because the tag names the files.\n\n"
              "## Pitfalls\nNever publish from a dirty tree, because the files then differ.\n\n"
              "## Verification\nInstall the published package in an empty folder and import it.")
SHOULD = ["yes: publish the library", "yes: cut a release of this package", "yes: push the new version"]
SHOULD_NOT = ["no: fix the failing test", "no: rename a variable", "no: write a changelog entry"]
REQUEST = "please publish the package to the registry and confirm it installs cleanly"
CONFIRM = "great, it installs fine in a clean folder, thanks"


def skill_op(candidate=0, name=SKILL_NAME, body=SKILL_BODY, files=None):
    return {"op": "create_skill", "candidate": candidate, "name": name, "title": "Package publication",
            "description": SKILL_DESCRIPTION, "body": body, "about": "repo", "requirements": [],
            "trigger_tests": {"should": list(SHOULD), "should_not": list(SHOULD_NOT)},
            "files": dict(files or {})}


def procedure(evidence, title="Release procedure"):
    return candidate(None, evidence, type="procedure", title=title, lesson="Publish in this order.")


class JudgeRunner(ScriptedRunner):
    """A ScriptedRunner that answers trigger calls itself: a request loads when `loads` says so."""

    def __init__(self, answers, loads=lambda text: text.startswith("yes")):
        super().__init__(answers)
        self.loads = loads

    def run(self, prompt, *, model, effort, schema, timeout):
        if schema is not TRIGGER_SCHEMA:
            return super().run(prompt, model=model, effort=effort, schema=schema, timeout=timeout)
        self.calls.append({"prompt": prompt, "model": model, "effort": effort, "schema": schema,
                           "timeout": timeout})
        shown = requests_in(prompt)
        return {"judgments": [{"index": i, "loads": self.loads(shown[i])} for i in range(6)]}
