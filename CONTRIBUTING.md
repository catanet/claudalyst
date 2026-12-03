<p>
  <a id="top"></a>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/contributing-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="assets/contributing-light.svg">
    <img src="assets/contributing-light.svg" alt="Contributing to Claudalyst: a branch with your change merging back after review" width="100%">
  </picture>
</p>

<p>
  <a href="README.md"><b>README</b></a> ·
  <a href="ARCHITECTURE.md"><b>Architecture</b></a> ·
  <a href="DEV.md"><b>Development</b></a> ·
  <a href="CONTRIBUTING.md"><b>Contributing</b></a> ·
  <a href="CODING_GUIDELINES.md"><b>Guidelines</b></a> ·
  <a href="SECURITY.md"><b>Security</b></a>
</p>

Thank you for helping. Claudalyst reads people's private sessions and writes into their repositories. A contribution is judged first on whether it keeps those promises, and only then on what it adds. This guide covers how to contribute; [CODING_GUIDELINES.md](CODING_GUIDELINES.md) covers how the code is written.

## Ways to help

- **Platform checks.** macOS and native Windows are not verified yet. Running a checklist under [`spikes/`](spikes/) on one of them and reporting the result with the **Platform check** issue form is among the most useful contributions right now.
- **Bug reports.** See [Reporting a bug](#reporting-a-bug).
- **Fixes and features.** For anything larger than a small fix, open an issue first and describe the problem before the solution. A change to what is learned, what is written into repositories, or what reaches a model needs agreement on the design before code.
- **Documentation.** Corrections to the README, the learn skill or the guides ([ARCHITECTURE.md](ARCHITECTURE.md), [DEV.md](DEV.md) and this one) are welcome.

Report security problems privately, as [SECURITY.md](SECURITY.md) describes. Never open a public issue for them.

## Reporting a bug

Open an issue with the **Bug report** form. It asks for:

- your Claudalyst version (`claudalyst version`), OS, Python and SQLite versions, and Claude Code version;
- what you did, what you expected, and what happened;
- the relevant excerpts of `claudalyst status`, not the whole output: it lists every repository root and sync-conflict names. Replace your home folder with `~`, and repository paths and names, profile (Claude Code folder) names and skill names with placeholders;
- the relevant lines of `logs/claudalyst.log` from the store, with the same replacements. Log lines hold reason codes, not transcript text, but can name a repository, profile or skill.

> [!CAUTION]
> Never paste transcript content, learned rules or skills from private work, or the contents of `state.db` into an issue. If a bug only shows with your data, describe its shape (a paste inside an answer, a skill with three supporting files) or build a synthetic session that reproduces it.

## Setting up

[DEV.md](DEV.md) has everything needed to work on the code: the [development setup](DEV.md#development-setup), how to run the suite on Python 3.9 and a current Python, the Pyright check, and how to [try a change in Claude Code](DEV.md#trying-a-change-in-claude-code) without it learning from your real work. [ARCHITECTURE.md](ARCHITECTURE.md) explains how the parts fit, and its [module map](ARCHITECTURE.md#module-map) shows where each part lives. The checklists under [`spikes/`](spikes/) record what only a live session can confirm.

## Making a change

1. **Branch from `main`.** Keep one logical change per branch.
2. **Write the test first.** Watch it fail for the reason you expect, then make it pass. A bug fix starts with a test that reproduces the bug.
3. **Run the whole suite and Pyright** before you push, as [DEV.md](DEV.md#development-setup) shows.
4. **Update what a user sees.** If behavior visible to a person changes, update the README, [DEV.md](DEV.md) (commands, settings and keys) and `skills/learn/SKILL.md` in the same change. If how a part works changes, update [ARCHITECTURE.md](ARCHITECTURE.md). If an assumption about Claude Code itself changes (a hook payload, a transcript record, a print-mode flag), update the matching checklist in `spikes/`.
5. **Keep the prompts in step with the code.** A change to what the code accepts from a model must keep `claudalyst/prompts/*.md` saying the same thing, and the other way round.

### Commit messages

Use [Conventional Commits](https://www.conventionalcommits.org/), with the module as the scope:

```text
fix(sync): keep a user's edit when the store moved on
feat(cli): select a session with capture --session
test(transcript): cover a paste that closes inside another paste
```

The subject states the change in the imperative, under 72 characters. The body, when needed, says why the change was made, not what the diff shows.

## Pull requests

Open the pull request against `main`. Its [template](.github/pull_request_template.md) asks for:

- **What and why.** The problem, and how the change solves it. Link the issue.
- **Trust boundaries touched.** Say whether the change touches transcript parsing, a model prompt or answer check, a write into a repository, git, the store's files, logging, or a hook. Say "none" if it touches none of them. Reviewers read these changes line by line.
- **How you tested it.** The new tests, and anything you checked by hand in a scratch profile.
- **Platforms.** Linux or WSL is the baseline. Say if you also ran it on macOS or Windows.

A pull request is ready for review when all of these hold; the template carries them as a checklist:

- [ ] the suite passes on Python 3.9 and on a current Python;
- [ ] `npx --yes pyright@1.1.414` reports 0 errors;
- [ ] new behavior has tests that pin its invariants, and a fix has a test that failed before it;
- [ ] hook and worker imports stay within the standard library, and vendored UI updates include wheel hashes and license files;
- [ ] no file holds a personal name, a machine path, a real transcript line or a token-shaped literal;
- [ ] user-visible changes are reflected in the README, DEV.md and the learn skill.

The maintainer reviews every pull request and may ask for changes. Expect questions on any line that crosses a trust boundary; they are how the [safety guarantees](ARCHITECTURE.md#safety-guarantees) stay true. The maintainer merges once the review is resolved.

## Licensing of contributions

Claudalyst is MIT-licensed. By opening a pull request, you agree that your contribution is licensed under the same terms, and that you have the right to contribute it.

## Conduct

Be direct, specific and kind. Critique code and ideas, never people. Assume good intent, and ask before you assume. Harassment, personal attacks and publishing anyone's private information are not tolerated, and the maintainer will remove such content and block its author. Report conduct problems privately to the maintainer at catanet@pm.me.

<p><sub><a href="#top">Back to top</a></sub></p>
