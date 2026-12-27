# Contributing

Thank you for your interest in `xcodebuild-linux-action-arm64`. Before opening an issue or pull request, please read [AGENTS.md](AGENTS.md) — it is the single source of truth for repository architecture, security invariants, scope boundaries, and review criteria.

## Scope

- **Welcome**: Bug fixes, security hardening, improvements to `actions/setup`, `actions/package`, `actions/verify`, the root iDroid `action.yml`, and well-tested additions that clearly belong inside the Linux cross-build / sign / verify / package toolchain.
- **Keep out of tree**: Downstream distribution or package-manager glue (such as Homebrew Cask renderers, Homebrew bottle managers, tap publishers, or standalone example scripts that do not integrate with this repository's actions).

## Pull Request Rules

1. **Discuss additions first**: Bug fixes and small security fixes can go straight to a PR. New features, new `actions/*` entrypoints, new workflows, and multi-PR plans require maintainer agreement in an issue **before** opening PRs.
2. **At most 2 open PRs per external contributor**: Please wait for review or closure before opening additional PRs. Batch-opening speculative PRs (especially across unapproved issues) will result in excess PRs being closed without review.
3. **Integrate cleanly**: Wire new options into the existing CLI (`cross_macos/__main__.py`), domain modules, and actions. Avoid standalone one-off modules, private helper imports across modules, or unexecuted example scripts.
4. **Test what you ship**:
   - Run `python3 -m unittest discover -s tests -v` locally and ensure Python 3.11+ compatibility.
   - Include real E2E coverage in CI when changing action inputs or packaging/verification behavior; state plainly what was mocked and what was not exercised.
5. **AI-assisted contributions**: AI tools are allowed, but you must disclose the harness/model in the PR description and take full responsibility for every line, security invariant, and test result. Unverified AI-generated PRs will be closed.
6. **License & Apple compliance**: All contributions are licensed under the [MIT License](LICENSE). Do not commit any Apple proprietary binaries, SDK files, certificates, or incompatible third-party code.

## Review Process

Pull requests are reviewed in batches against the three-stage gate in [AGENTS.md](AGENTS.md) (requirement → approach & evidence → code & security). Pinging maintainers does not expedite review.
