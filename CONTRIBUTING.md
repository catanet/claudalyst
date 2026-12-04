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

Thank you for helping. Claudalyst reads people's private sessions and writes into their repositories, so a contribution is judged first on whether it keeps those promises, then on what it adds.

## Ways to help

- **Platform checks.** macOS and native Windows are not verified yet. Running a checklist under [`spikes/`](spikes/) and reporting it with the **Platform check** issue form helps most right now.
- **Bug reports.** See below.
- **Fixes and features.** For anything beyond a small fix, open an issue first and describe the problem before the solution. A change to what is learned, what is written into repositories or what reaches a model needs agreement on the design before code.
- **Documentation** corrections are welcome.

Report security problems privately, as [SECURITY.md](SECURITY.md) describes.

## Reporting a bug

Use the **Bug report** form. It asks for your versions (`claudalyst version`, OS, Python, SQLite, Claude Code), what you did and expected, and the relevant excerpts of `claudalyst status` and the store's `logs/claudalyst.log`. Replace your home folder with `~`, and repository, profile and skill names with placeholders.

> [!CAUTION]
> Never paste transcript content, learned rules or skills from private work, or `state.db` into an issue. Describe the shape of your data instead, or build a synthetic session that reproduces the bug.

## Making a change

[DEV.md](DEV.md) has the setup and how to try a change in Claude Code, and [CODING_GUIDELINES.md](CODING_GUIDELINES.md) the rules the code follows.

1. **Branch from `main`**, one logical change per branch.
2. **Write the test first** and watch it fail for the reason you expect.
3. **Run the whole suite on Python 3.9 and a current Python, and Pyright.**
4. **Update the doc whose reader the change affects**, in the same change: the README and `skills/learn/SKILL.md` for what a user sees, ARCHITECTURE.md for how a part works, the matching `spikes/` checklist for an assumption about Claude Code itself.
5. **Keep `claudalyst/prompts/*.md` and the answer checks in step.**

Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/) with the module as the scope, an imperative subject under 72 characters, and a body that says why:

```text
fix(sync): keep a user's edit when the store moved on
```

## Pull requests

Open it against `main` and fill in the [template](.github/pull_request_template.md): what and why, the trust boundaries touched (transcript parsing, a prompt or answer check, a repository write, git, the store's files, logging, a hook, or none), how you tested it, and the platforms you ran it on. Its checklist must be complete before review. Expect questions on any line that crosses a trust boundary. The maintainer merges once the review is resolved.

## Licensing and conduct

Contributions are licensed under the project's MIT terms, and opening a pull request confirms you have the right to contribute it.

Be direct, specific and kind; critique code, not people. Harassment, personal attacks and publishing private information are removed and their authors blocked. Report conduct problems privately to catanet@pm.me.

<p><sub><a href="#top">Back to top</a></sub></p>
