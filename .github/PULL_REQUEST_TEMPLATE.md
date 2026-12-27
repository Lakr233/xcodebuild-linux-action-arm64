<!--
Before opening a PR, please read AGENTS.md and CONTRIBUTING.md:
- External contributors: keep at most 2 open PRs at a time.
- Additions (new features, actions, workflows, examples): link an issue with maintainer agreement first.
Delete comments that do not apply.
-->

## What and why

<!-- Describe the concrete problem or bug and what this PR changes. Link any related issue (`Fixes #...` / `Refs #...`). -->

## Scope & maintenance

<!-- For bug fixes, write "Bug fix." For additions, explain in 2-3 lines why this belongs in this repository rather than a caller script, and list any new public inputs, actions, or modules. -->

## Testing & evidence

<!--
Commands you ran and what you observed. Distinguish real runs from mocked unit tests,
and state plainly anything you could not exercise (e.g. live Apple Notary, ARM64 iDroid guest).
-->

- [ ] `python3 -m unittest discover -s tests -v`

## AI assistance

<!-- Tool/harness and model (e.g. "Codex / gpt-5.2-codex", "Claude Code / Opus"), or "None". -->

## Checklist

- [ ] I have read [AGENTS.md](AGENTS.md) and [CONTRIBUTING.md](CONTRIBUTING.md).
- [ ] I currently have at most 2 open PRs in this repository (including this one).
- [ ] No Apple proprietary files, credentials, or third-party runtime dependencies are introduced.
- [ ] Changes integrate with existing CLI/actions rather than adding isolated one-off scripts.
