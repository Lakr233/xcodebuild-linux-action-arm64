# AGENTS.md

Canonical guidance for human contributors, coding agents, and automated PR reviewers working in `owngoal-dev/xcodebuild-linux-action-arm64`.

## Project Overview & Repository Map

This repository provides two complementary Linux-only toolchains for building, signing, notarizing, verifying, and packaging Apple targets without macOS runners:

| Area | Paths | Responsibility |
| --- | --- | --- |
| Cross-compile & packaging core | `cross_macos/` | Clean-room Python 3.11+ standard-library implementation: Apple CLT SDK streaming (`apple_clt.py`), LLVM/`rcodesign` provisioning (`tools.py`, `wrappers.py`), signing & notarization (`signing.py`), `.dmg`/`.pkg`/`.xcframework`/`.icns`/archive packaging (`dmg.py`, `pkg.py`, `xcframework.py`, `icns.py`, `archives.py`, `package.py`), Mach-O/linkage/entitlement verification (`macho.py`, `linkage.py`, `entitlements.py`, `verify.py`), and unified CLI entrypoint (`__main__.py`). |
| Node action wrappers & teardown | `dist/{setup,package,exec,post}.mjs`, `actions/{setup,package,verify}/action.yml` | Zero-dependency Node 24 entrypoints and guaranteed `post:` scrubbing of ephemeral Apple SDKs and temporary credentials. |
| Headless `xcodebuild` via iDroid | `action.yml`, `.github/workflows/reusable-xcodebuild.yml`, `scripts/`, `patches/`, `tools/tart-xcode-extract/` | ARM64 Linux provisioning of headless macOS rootfs + Xcode via `tiann/iDroid`, guest networking, offline SwiftPM pre-fetch, and scoped cleanup. |
| Tests & CI | `tests/`, `.github/workflows/{test-macos-cross,test-guest-network,sync-xcode-toolchain}.yml` | Portable unit tests (Linux & macOS) and real Linux E2E builds on `ubuntu-24.04` and `ubuntu-24.04-arm`. |

## Non-Negotiable Rules

1. **Zero Apple proprietary content and zero SDK redistribution**
   - Never commit Apple binaries, frameworks, SDKs, firmware assets, keys, certificates, or APSL/incompatible code. Everything in this repository is MIT-licensed.
2. **Zero runtime third-party dependencies**
   - `cross_macos/` must use only the Python 3.11+ standard library (do not require Python 3.12+-only APIs unless the baseline is explicitly raised).
   - `dist/*.mjs` must use only Node built-ins (no `node_modules` or `package.json` runtime dependencies).
3. **Security and credential hygiene**
   - Never pass secrets, P12 passwords, or API keys on command lines or write them into shared `$HOME` paths. Always use `0600` temp files inside private `mktemp`/`TemporaryDirectory` locations, mask secrets, and register unconditional cleanup (`register_cleanup_path`, `post.mjs`, or `trap ... EXIT`).
   - All external downloads must enforce HTTPS, redact credentials/query strings from logs, verify SHA-256 digests when pinned, and block path traversal (`ZipSlip`, `TarSlip`, escaping symlinks) before extraction.
   - Guard destructive host disk cleanup (`free-disk-space`) to `RUNNER_ENVIRONMENT == github-hosted` so self-hosted runners are never damaged.
   - Never add workflows that check out or execute untrusted PR code under `pull_request_target`, or workflows that rely on hardcoded non-existent artifacts.
4. **Cohesive integration over orphan scripts**
   - Integrate new capabilities into the existing unified CLI (`cross_macos/__main__.py`), existing domain modules (`signing.py`, `verify.py`, `package.py`, `tools.py`), and existing actions (`actions/setup`, `actions/package`, `actions/verify`).
   - Do not add standalone `python3 -m cross_macos.<one_off>` modules that bypass existing abstractions or import underscore-prefixed private helpers (e.g. `_sign_single`, `_certificate_path`) from other modules.
   - Do not introduce new top-level `actions/*` entrypoints or `examples/*` glue scripts without prior maintainer consensus in an issue.

## Scope Boundaries

- **In scope**: Linux-native macOS/iOS cross-compilation, Mach-O inspection, code signing, Apple Notary API submission, Apple packaging (`.app`, plugins, `.dmg`, `.pkg`, `.xcframework`, `.dSYM`, archives), and headless `xcodebuild` / `swift test` on ARM64 Linux via iDroid.
- **Out of scope**: Downstream distribution glue loosely coupled to this toolchain (e.g., Homebrew Cask generators, Homebrew bottle/formula managers, package-manager tap publishers, updater manifest renderers). Keep those in caller repositories.

## Three-Stage Review Gate

Every PR (reviewed by a maintainer or an automated reviewer) is evaluated in strict order. Failing an earlier stage stops review until resolved:

1. **Stage 1 — Requirement**
   - **Bug fixes, security hardening, and parity wiring** (exposing an already-implemented CLI check on its existing action) pass when the problem is concrete and real.
   - **Additions** (new features, new action inputs/outputs, new sub-actions, new workflows, new examples) must earn their ongoing maintenance cost:
     1. Who needs it, and what can they not do today?
     2. Why does it belong in this repository rather than a caller script or downstream repository?
     3. What permanent surface and unverified external assumptions does it oblige maintainers to keep working?
     4. Does it work end-to-end under real Linux/macOS constraints (not a partial stub that leaves the hard part—such as dependency relocation—unsolved)?
     5. Is it the smallest cohesive change that meets the need, without overlapping another open PR?
2. **Stage 2 — Approach & Verification Evidence**
   - Must follow existing module boundaries and security invariants.
   - **Real evidence over pure mocks**: unit tests may mock external network/Apple services, but new action inputs, CLI workflows, or examples must be exercised end-to-end where possible. Unexecuted examples, unverified CI workflows, or features marked "untested" for their core path will not be merged.
   - Do not add `macos-latest` workflows to PR CI; this repository is Linux-first.
3. **Stage 3 — Code & Security**
   - Check correctness, regressions, secret handling, filesystem/mount safety, and portability across Linux and macOS test hosts.

## PR Queue Discipline

- External contributors should keep **at most 2 open PRs at a time**. Wait for review/merge before opening more.
- Open an issue and wait for maintainer agreement before submitting new features, new sub-actions, or multi-PR series. Do not burst-open multiple speculative PRs against unapproved issues.
- Keep each PR self-contained and focused; do not fragment a single cohesive feature into disconnected orphan modules.

## Local Verification

Run from the repository root before opening or updating a PR:

```bash
python3 -m unittest discover -s tests -v
```

For changes affecting `actions/*`, `dist/*`, or `cross_macos/*`, confirm the GitHub Actions workflow `.github/workflows/test-macos-cross.yml` passes on both `ubuntu-24.04` and `ubuntu-24.04-arm`.
