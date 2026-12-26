# Apple `xcodebuild` & `swift test` on ARM64 Linux (`ubuntu-24.04-arm`) via `iDroid`

Run unmodified Apple `xcodebuild`, `swift test`, `swiftc`, `clang`, `actool`, `ibtoold`, `dsymutil`, and macOS test harnesses natively on GitHub Actions **`ubuntu-24.04-arm`** via [`tiann/iDroid`](https://github.com/tiann/iDroid) — no macOS runner, no Custom Image, no `ikernel` patches.

## Quick Start (Composite Action Step)

Your repository checked out via `actions/checkout` is automatically bind-mounted at `/work/workspace` inside the macOS guest. Enable `prepare-swiftpm: "true"` to pre-fetch `Package.resolved` dependencies, binary `.xcframework`s, local `Packages/*/.build` checkouts, and `WebUI` (`pnpm`/`npm`) on the Linux host before entering the guest:

```yaml
jobs:
  build-and-test:
    runs-on: ubuntu-24.04-arm
    steps:
      - uses: actions/checkout@v4

      - name: Build & test with Apple Xcode on ARM64 Linux
        uses: Lakr233/xcodebuild-linux-action-arm64@main
        with:
          prepare-swiftpm: "true"
          command: |
            swift test --package-path Packages/MyKit --disable-automatic-resolution
            xcodebuild \
              -project MyApp.xcodeproj \
              -scheme MyApp \
              -configuration Release \
              -destination 'generic/platform=iOS' \
              -derivedDataPath /work/dd \
              -clonedSourcePackagesDirPath /work/SourcePackages \
              -disableAutomaticPackageResolution \
              -skipPackageUpdates \
              CODE_SIGNING_ALLOWED=NO \
              CODE_SIGNING_REQUIRED=NO \
              CODE_SIGN_IDENTITY="" \
              build
```

### Multi-step Usage (Setup once, run multiple commands)

```yaml
      - name: Setup Apple Xcode on ARM64 Linux
        id: xcode
        uses: Lakr233/xcodebuild-linux-action-arm64@main
        with:
          prepare-swiftpm: "true"

      - name: Run unit tests & xcodebuild
        run: |
          "${{ steps.xcode.outputs.runner }}" \
            --root "${{ steps.xcode.outputs.root }}" \
            --ikernel "${{ steps.xcode.outputs.ikernel }}" \
            -- /bin/sh -c 'cd /work/workspace && make harness && xcodebuild -version'
```

### Reusable Workflow Template

```yaml
jobs:
  build-ios:
    uses: Lakr233/xcodebuild-linux-action-arm64/.github/workflows/reusable-xcodebuild.yml@main
    with:
      command: |
        xcodebuild -scheme MyApp -destination 'generic/platform=iOS' CODE_SIGNING_ALLOWED=NO build
```

## Verified Compatibility — OwnGoal 6-App Suite (`ubuntu-24.04-arm`, Run `#51937155315`)

All 6 real-world iOS apps (including LaunchDaemons, CLI tools, Widgets, C/Tree-sitter submodules, binary `.xcframework`s, Asset Catalogs via `actool`, and `WebUI` via `pnpm`/`npm` + `sips`) compiled cleanly to arm64 Mach-O (`sdk 27.1`) on free public 4-core `ubuntu-24.04-arm` runners (**78–83 GB free** remaining on the 145 GB root disk):

| App | Repo & Ref | iOS Release `xcodebuild` | Build Time | Verified Output (`arm64`, `sdk 27.1`) | Host Unit Tests (`swift test` / `make harness`) |
|---|---|---|---:|---|---|
| **Inspector** | `owngoal-dev/Inspector@main` | **PASS** | 77s | `Inspector.app`, `inspectord`, `inspector` (`minos 15.0`) | 3/4 harnesses pass (`DataLayer`, `SceneRestoration`, `DelayedLoading`); 1 container-mirror `stat` check fails |
| **Xrash** | `owngoal-dev/Xrash@main` | **PASS** | 202s | `Xrash.app`, `xrashd`, `libarchive.framework` (`minos 15.0`) | 95 XCTests pass in `XrashKit`; `SymbolStoreTests` scanning 6.8 GB `dyld_shared_cache` exceeds timeout |
| **iGhostVT** | `owngoal-dev/iGhostVT@main` | **PASS** | 336s | `iGhostVT.app`, `iGhostVTWidgets.appex` (`minos 15.0`) | 9/10 standalone harnesses pass + 820+ `ok` checks (`PTYHarness` stalls at multi-peer flow control) |
| **Fila** | `owngoal-dev/Fila@main` | **PASS** | 370s | `Fila.app` + `WebUI` + `libarchive.framework` (`minos 15.0`) | **744 / 782 (95.1%)** `FilaKit` tests pass (11/14 targets 100%); 38 OS/ext4/headless failures |
| **Irisin** | `Lakr233/Irisin@main-4.0` | **PASS** | 408s | `irisin.app`, `irisind`, `irisin-install`, `irisin-cli`, `WebUI` (`minos 15.0`) | **`AptRepository` 214/214 (100%)**, **`IrisinWeb` 18/18 (100%)**; `IrisinKit` compiles in 40s (test runner stalls) |
| **Apelin** | `owngoal-dev/Apelin@main` | **PASS** | 964s | `Apelin.app` + `libarchive`/`libgit2` + Runestone/submodules (`minos 16.0`) | Python audit/lint **25/25**, **`ApelinFormats` 26/26**, **`ApelinToolchain` 24/24**, **`ApelinDiagnostics` 33/33** (all 100%); `ApelinKit` 55+ pass before cap; `ExecutableWatch` hits `EVFILT_VNODE` quirk |

### Known Guest / Kernel Boundaries for Unit Tests

While **iOS Release `xcodebuild` is 6/6 green**, strict OS-level macOS host unit tests occasionally expose expected differences between Linux ext4 + `ikernel` and a physical APFS/XNU Mac:

- **Filesystem semantics (ext4 vs APFS)**: BSD `chflags` (`UF_IMMUTABLE`), macOS ACLs (`acl_get_file`), sparse-file hole cloning (`clonefile`), and atomic `renamex_np(RENAME_SWAP)` are not supported on Linux ext4.
- **Guest UID (`root`)**: Tests run as `root` inside `ikernel`, so tests expecting `EACCES` on `000` / read-only directories or non-root `st_uid` ownership fail.
- **Headless / no GPU**: AVFoundation / VideoToolbox / CoreMedia frame extraction tests fail without WindowServer/GPU services.
- **Kernel edge cases**: `EVFILT_VNODE` `NOTE_DELETE` (`Apelin` `ExecutableWatch`), `/dev` `getattrlistbulk`, multi-peer PTY backpressure, and `MachOKit` scanning the 6.8 GB `dyld_shared_cache_arm64e`.

## Toolchain Modes (`with.toolchain-mode`)

| Mode | Description |
|---|---|
| `release` (default) | Streams a pre-trimmed `Xcode.app + SDK + first-launch PrivateFrameworks` `.tar.zst` bundle from a GitHub Release (`toolchain-repo` / `toolchain-tag` / `toolchain-asset`). |
| `url` | Streams a `.tar.zst` bundle from any direct HTTPS `toolchain-url` (e.g. Cloudflare R2 / S3 / Azure Blob). |
| `xcfetch` | Fetches official `Xcode.xip` directly from Apple Developer CDN using [`lbr77/xcfetch`](https://github.com/lbr77/xcfetch) + [`saagarjha/unxip`](https://github.com/saagarjha/unxip) (requires `xcfetch-cookies-b64`). |

## Repository Layout

- `action.yml`: Composite GitHub Action for any `ubuntu-24.04-arm` workflow.
- `.github/workflows/reusable-xcodebuild.yml`: Reusable `workflow_call` template.
- `.github/workflows/owngoal-six-suite.yml`: 6-way parallel verification matrix (`Apelin`, `Fila`, `Inspector`, `Irisin`, `Xrash`, `iGhostVT` — unit tests + iOS Release `xcodebuild`).
- `.github/workflows/linux-xcodebuild.yml`: Standalone `Irisin` end-to-end demo workflow.
- `scripts/setup-idroid-macos.sh` + `patches/fwprep-headless-macos.py` + `scripts/fetch-macos-firmware.py`: builds `ikernel` + headless-pruned `fwprep`, downloads macOS 27.2.1 IPSW members via HTTP Range from Apple CDN, unpacks a pruned headless rootfs, and configures headless `/sbin/launchd` (without `WindowServer`).
- `scripts/fetch-toolchain.sh`: streams and activates the Xcode toolchain (`release` / `url` / `xcfetch`).
- `scripts/prepare-swiftpm-offline.py`: generic Linux host-side SwiftPM checkout + binary `.xcframework` extraction (with `swift package dump-package` fallback) + local `Packages/*/.build` population + `WebUI` build (`pnpm`/`npm`, delegating `/usr/bin/sips` to `ikernel`).
- `scripts/run-xcodebuild-linux.sh`: reusable Linux step wrapper that boots headless `/sbin/launchd` inside `ikernel`, streams guest logs, and returns the exact exit code.
