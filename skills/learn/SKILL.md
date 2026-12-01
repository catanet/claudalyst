---
name: learn
description: Use when the person wants to review, confirm, remove, restore or correct what Claudalyst learned from their sessions, save the current work as a skill, choose Claudalyst's settings, or check its status, pause it, resume it or backfill from older sessions.
---

# Claudalyst: learned rules and skills

## When to use

The person asks what was learned, wants to change it, save the current work as a skill, choose settings, or check status, pause, resume or backfill.

## Steps

Run every command as `sh "<base directory>/../../hooks/launch.sh" <command>`. `<base directory>` is shown as "Base directory for this skill" when the skill loads. If it is missing, stop and tell the person; never guess. By default run `review`.

- `review [--page N]`: prints what changed since the last review, then proposed edits (`--page 2`: older ones). Show it as printed, then offer to confirm, remove or correct items. The last line is a receipt.
- `confirm --all --receipt R` or `confirm ID...`: confirms items; `R` is the agreed review's receipt.
- `remove ID...` or `forget ID...`: removes and remembers items. `--repo R` limits it to one repository.
- `restore ID...`: brings a removed item back.
- `proposal ID` shows a proposed edit; `accept ID...` or `reject ID...` keeps or drops it; `reject` restores the stored version.
- `edit ID` then `save ID --file PATH`: applies a correction the person states. `edit` prints the fields as JSON. Change only what the correction touches, keep `revision`, write the JSON to a temporary file outside the repository, and run `save`.
- `capture [--session ID] [--hint "TEXT"]`: queues the current session's recent part, with a note. Pass `--session ${CLAUDE_SESSION_ID}` when it shows as an id.
- `status`: prints counts, runs and failures.
- `pause` and `resume`: stop or restart learning for the current folder.
- `backfill [--days N] [--session ID]`: queues older sessions of this repository. Pass `--session` as for `capture`.
- `config` prints the settings; `config set KEY VALUE` changes one. To set up, ask the person each question below, then run `config set` for every answer, defaults included.
  - `shared_edits` `local` or `global`: an edit to a shared skill stays a copy here, or changes it everywhere.
  - `edits_confirm` `yes`, `no` or `propose`: a folder edit is imported confirmed, imported unconfirmed, or held for `accept`.
  - `personal_rules` `hold` or `immediate`: whether a rule for everywhere waits for confirmation.
  - `git_exclude` `on` or `off`: whether skill folders go in the git exclude file.

Use ids exactly as printed.

## Pitfalls

- A line `claudalyst: <code>` means the command was refused. Tell the person the code and stop.
- `session-unknown` means the session is not recorded for this repository under this shell's account, as when `CLAUDE_CONFIG_DIR` is unset but Claude Code keeps its folder elsewhere. The hook captures it anyway.
- `save` refused as `conflict` or `stale` means the item changed after `edit`: run `edit` again and redo the correction.
- Never edit learned folders by hand; use `edit`.
- Never run `purge` or any removal unless the person explicitly asks.
- Confirm only what the person agreed to.

## Verification

- Exit code 0 means done. Each change prints one line, such as `confirmed` or `set`.
- Run `review`, `status` or `config` to see the result.
