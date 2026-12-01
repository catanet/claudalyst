---
name: learn
description: Use when the person wants to review, confirm, remove, restore or correct what Claudalyst learned from their sessions, save the current work as a skill, choose Claudalyst's settings, or check its status, pause it, resume it or backfill from older sessions.
---

# Claudalyst: learned rules and skills

## When to use

The person asks what was learned, wants to change it, save work as a skill, or check status or settings.

## Steps

Run every command as `sh "<base directory>/../../hooks/launch.sh" <command>`. `<base directory>` is shown as "Base directory for this skill" when the skill loads. If it is missing, stop and tell the person. Default: `review`.

- `review [--page N]`: prints changes since the last review, then proposed edits (`--page 2`: older ones). Show it as printed; offer to confirm, remove or correct.
- `confirm --all --receipt R` or `confirm ID...`: confirms items; `R` is the agreed review's receipt.
- `remove ID...` or `forget ID...`: removes and remembers items; `--repo R` limits it to one repository.
- `restore ID...`: brings a removed item back.
- `proposal ID` shows a proposed edit; `accept ID...` or `reject ID...` keeps or drops it; `reject` restores the stored version.
- `edit ID` then `save ID --file PATH`: applies a stated correction. `edit` prints the fields as JSON. Change only what the correction touches, keep `revision`, write the JSON to a temporary file outside the repository, then `save`.
- `capture [--session ID] [--hint "TEXT"]`: queues the current session's recent part. Always pass `--session ${CLAUDE_SESSION_ID}`; if it shows no id, stop and tell the person.
- `status`: prints counts, runs, failures.
- `pause` and `resume`: stop or restart learning here.
- `backfill [--days N] [--session ID]`: queues older sessions of this repository. In a session, pass `--session ${CLAUDE_SESSION_ID}`.
- `config` prints settings; `config set KEY VALUE` changes one. To set up, ask each question below, then `config set` every answer.
  - `shared_edits` `local` or `global`: an edit to a shared skill stays a copy here, or changes it everywhere.
  - `edits_confirm` `yes`, `no` or `propose`: a folder edit is imported confirmed, imported unconfirmed, or held for `accept`.
  - `personal_rules` `hold` or `immediate`: whether a rule for everywhere waits.
  - `git_exclude` `on` or `off`: whether skill folders go in the git exclude file.

Use ids as printed.

To save the current work as a skill, run `capture --hint` naming the procedure. It only queues the session; a skill exists only if screening returns a procedure.

## Pitfalls

- A line `claudalyst: <code>` means the command was refused. Tell the person the code; stop, unless noted.
- `session-unknown` means the session is not recorded for this repository under this shell's account (for example `CLAUDE_CONFIG_DIR` is unset). The hook captures it anyway, unless `CLAUDALYST_DISABLE=1` is set (nothing is captured then).
- `save` refused as `conflict` or `stale` is recoverable: the item changed after `edit`; rerun `edit` and redo it.
- Never hand-edit learned folders; use `edit`.
- Never run `purge` or any removal unless the person explicitly asks.
- Confirm only what the person agreed to.

## Verification

- Exit code 0 means success. `capture` and `backfill` only queue sessions; learning finishes later, so an immediate `review` may not show it.
- Run `review`, `status` or `config` for the result.
