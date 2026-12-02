# Spike S4: skill file format and live pickup

Owner-run, in a scratch repository (not a real project). It checks what only a live Claude Code session can show: that a skill written by `render_skill_md` is picked up mid-session, that the frontmatter is accepted, and that the extra `metadata` keys are ignored.

## Steps

1. In a scratch repository, create the folder first: `mkdir -p .claude/skills`. Then start a Claude Code session and leave it open.
2. From a second terminal, with the scratch repository as the working folder, write the skill. First set `CLAUDALYST_CHECKOUT` to the path of the Claudalyst checkout (it may contain spaces), for example `export CLAUDALYST_CHECKOUT="/path/with spaces"`:

   ```
   PYTHONPATH="$CLAUDALYST_CHECKOUT" python3 - <<'PY'
   from pathlib import Path
   from claudalyst.skillfile import render_skill_md, write_skill_folder
   md = render_skill_md("learned-spike-check", "Spike check skill: reply SPIKE-OK",
                        "Reply with the single word SPIKE-OK.", "spike-1", 1, True)
   write_skill_folder(Path(".claude/skills/learned-spike-check"), md, {})
   PY
   ```

3. In the live session, ask which skills are available, then invoke `/learned-spike-check`.
4. Edit the `description:` line of `.claude/skills/learned-spike-check/SKILL.md` (for example, change the wording), then ask which skills are available again.

5. Repeat steps 1 to 4 in a second scratch repository, this time without creating `.claude/skills/` before the session starts (the folder appears only in step 2). Note whether the skill is picked up without a restart or only after one.

## Expected

- With `.claude/skills/` present at session start, the skill is available in step 3 without restarting the session. Record the step 5 case separately; it may need a restart.
- No frontmatter warning or error appears.
- The description with a colon appears intact, and the edit from step 4 is picked up.
- The `metadata` keys (`claudalyst-id`, `claudalyst-version`) cause no warning and have no visible effect.

## Record

Note the Claude Code version and the result of each expectation. If a frontmatter warning appears, record its exact text.
