# Apple `xcodebuild` & `swift test` on ARM64 Linux (`ubuntu-24.04-arm`) via `iDroid`

Run unmodified Apple `xcodebuild`, `swift test`, `swiftc`, `clang`, `actool`, `ibtoold`, `dsymutil`, `sips`, and macOS host scripts natively on GitHub Actions **`ubuntu-24.04-arm`** via [`tiann/iDroid`](https://github.com/tiann/iDroid) — no macOS runner, no Custom Image required, no `ikernel` patches.

## Architecture: Two-Layer Hybrid Environment

| Layer | What Runs Here | Best Used For |
|---|---|---|
| **Linux Host (`ubuntu-24.04-arm`)** | Native Linux `apt`, Node/`pnpm`/`npm`, Python, `git`, `dpkg-deb`, `ldid`, `rcodesign`, `curl` | Non-Apple tooling, frontend `WebUI` builds, `.deb`/`.ipa` packaging, artifact upload, optional offline SwiftPM pre-fetching. |
| **macOS Guest (`ikernel` + headless `launchd`)** | Unmodified Apple ARM64 Mach-O binaries (`xcodebuild`, `swift`, `swift test`, `clang`, `actool`, `ibtoold`, `dsymutil`, `otool`, `plutil`, `sips`) + `idroid-dns` | iOS / Mac Catalyst / macOS builds, Asset Catalog compilation, SwiftPM unit tests, and macOS scripts. |

The checked-out repository (`GITHUB_WORKSPACE`) is bind-mounted into **`/work/workspace`** inside the macOS guest so both layers share files seamlessly.

## Transparent macOS Guest Networking (`enable-network: "true"`, default)

When `enable-network: "true"` (enabled by default), the action automatically:
1. Compiles iDroid's macOS `/usr/libexec/idroid-dns` daemon natively inside `ikernel` using Xcode's own `clang` (no physical Mac required).
2. Registers `dev.idroid.dns` via `fwprep job`, serving both **`Network.framework` / `URLSession` (`com.apple.dnssd.service`)** and **libc `getaddrinfo` via `mDNSResponder` (`127.0.0.1:53` -> Linux host `/etc/resolv.conf`)**.
3. Syncs the Linux host CA bundle (`/etc/ssl/certs/ca-certificates.crt`) to `/etc/ssl/idroid-host-ca.pem` and exports `SSL_CERT_FILE`, `CURL_CA_BUNDLE`, `GIT_SSL_CAINFO`, and any host `HTTP(S)_PROXY` / `NO_PROXY` variables into every guest command.
4. Waits briefly for `configd` + `idroid-dns` to publish `/var/run/resolv.conf` before starting your script, so `curl`, `git`, `python3`, `URLSession`, and online `swift package resolve` work transparently inside macOS scripts.

> **Tip**: For large projects with many SwiftPM dependencies or `WebUI/`, keeping `prepare-swiftpm: "true"` is still faster because the Linux host clones repos, initializes git submodules, extracts binary `.xcframework`s, and compiles `WebUI` in parallel before entering `launchd`.

## Quick Start (Composite Action Step)

```yaml
jobs:
  build-ios:
    runs-on: ubuntu-24.04-arm
    steps:
      - uses: actions/checkout@v4

      - name: Build with Apple Xcode on ARM64 Linux
        uses: owngoal-dev/xcodebuild-linux-action-arm64@main
        with:
          prepare-swiftpm: "true"
          command: |
            xcodebuild \
              -project MyApp.xcodeproj \
              -scheme MyApp \
              -configuration Release \
              -destination 'generic/platform=iOS' \
              -derivedDataPath /work/workspace/build/dd \
              -clonedSourcePackagesDirPath /work/SourcePackages \
              -disableAutomaticPackageResolution \
              -skipPackageUpdates \
              -skipMacroValidation \
              -skipPackagePluginValidation \
              CODE_SIGNING_ALLOWED=NO \
              CODE_SIGNING_REQUIRED=NO \
              CODE_SIGN_IDENTITY="" \
              build

      - uses: actions/upload-artifact@v4
        with:
          name: MyApp-Release
          path: build/dd/Build/Products/Release-iphoneos/*.app
```

### Multi-Step Hybrid Usage (Linux host + macOS guest)

Omit `command` to provision once, then freely mix Linux host steps (`apt`, `dpkg-deb`, `ldid`, `actions/upload-artifact`) and macOS guest steps (`swift test`, `xcodebuild`):

```yaml
      - name: Setup Apple Xcode on ARM64 Linux
        id: xcode
        uses: owngoal-dev/xcodebuild-linux-action-arm64@main
        with:
          prepare-swiftpm: "true"

      - name: Run unit tests & xcodebuild in macOS guest
        run: |
          "${{ steps.xcode.outputs.runner }}" \
            --root "${{ steps.xcode.outputs.root }}" \
            --ikernel "${{ steps.xcode.outputs.ikernel }}" \
            -- /bin/bash -c 'cd /work/workspace && swift test --package-path Packages/MyKit --disable-automatic-resolution'

      - name: Package artifacts on Linux host
        run: |
          sudo apt-get install -y dpkg
          # Products written under /work/workspace/... are directly accessible here
```

### Reusable Workflow Template

```yaml
jobs:
  build-ios:
    uses: owngoal-dev/xcodebuild-linux-action-arm64/.github/workflows/reusable-xcodebuild.yml@main
    with:
      command: |
        xcodebuild -scheme MyApp -destination 'generic/platform=iOS' CODE_SIGNING_ALLOWED=NO build
```

## Homebrew & Third-Party CLI Tools

- **General CLI tools** (`dpkg-deb`, `jq`, `cmake`, `ninja`, `node`/`pnpm`, `python3`, `zstd`, `ldid`, `rcodesign`, `swiftformat`): install natively on the **Linux host** (`apt-get`, GitHub Actions `setup-*`, or Linux ARM64 releases) — fastest and zero compatibility risk.
- **macOS-only Mach-O binaries**: rather than running full `brew install` inside the guest, fetch prebuilt ARM64 Homebrew bottles (`arm64_sequoia` / `arm64_sonoma` `.bottle.tar.gz`) on the Linux host and extract them under `${{ steps.xcode.outputs.root }}/opt/homebrew/` (`/opt/homebrew/bin` is already on the guest `PATH`).

## Toolchain Modes & Upgrading Xcode (e.g. Xcode 27.3)

| Mode (`with.toolchain-mode`) | Description |
|---|---|
| `release` (default) | Streams a pre-trimmed `Xcode.app + SDK + first-launch PrivateFrameworks` `.tar.zst` archive from a GitHub Release (`toolchain-repo` / `toolchain-tag` / `toolchain-asset`). |
| `url` | Streams a `.tar.zst` archive from any direct HTTPS `toolchain-url` (e.g. Cloudflare R2 / S3 / Azure Blob). |
| `xcfetch` | Fetches official `Xcode.xip` directly from Apple Developer CDN using [`lbr77/xcfetch`](https://github.com/lbr77/xcfetch) + [`saagarjha/unxip`](https://github.com/saagarjha/unxip) (requires `xcfetch-cookies-b64` and `xcode-version`). |

### Automated Toolchain Sync from `MiniMillionaire/macos-image` (Xcode 27.3+)

No Apple ID or macOS host is required to publish new Xcode toolchains. The scheduled workflow [`.github/workflows/sync-xcode-toolchain.yml`](.github/workflows/sync-xcode-toolchain.yml) runs weekly (and on manual `workflow_dispatch`) on `ubuntu-24.04-arm`:
1. Queries `ghcr.io/minimillionaire/macos-golden-gate-slim-xcode` via anonymous GHCR token for the latest stable `<macos>-xcode<ver>` tag (e.g. `27.3.1-xcode27.3`).
2. Streams APFS blocks on demand using [`tools/tart-xcode-extract`](tools/tart-xcode-extract/main.go) (`github.com/blacktop/go-apfs` + LRU 512 MiB zstd chunk reader, no FUSE/sudo needed).
3. Normalizes `/Applications/Xcode_<ver>.app` -> `Applications/Xcode.app` (keeping `MacOSX`, `iPhoneOS`, `iPhoneSimulator`, and `Icon Composer.app` / `ictool`), bundles `/Library/Developer/PrivateFrameworks` + `/Library/Apple`, and extracts `arm64`-thinned `Metal.xctoolchain` from `com_apple_MobileAsset_MetalToolchain`.
4. Audits 100% `root:wheel` ownership, publishes `toolchain-xcode-<ver>` (`xcode-<ver>-trimmed.tar.zst` + `xcode-<ver>-metal.tar.zst`), and immediately smoke-tests `xcodebuild`, `swiftc`, `clang`, `metal`, and `ictool` inside `iDroid`.

To use a synced Xcode 27.3 release in your workflow:

```yaml
      - uses: owngoal-dev/xcodebuild-linux-action-arm64@main
        with:
          toolchain-tag: toolchain-xcode-27.3
          toolchain-asset: xcode-27.3-trimmed.tar.zst
          toolchain-extras-asset: xcode-27.3-metal.tar.zst
          prepare-swiftpm: "true"
          command: xcodebuild ...
```

## Verified Compatibility — 8 Real-World Apps & Transparent Guest Networking (`ubuntu-24.04-arm`)

All **8 real-world apps** across **10 build targets** (OwnGoal 6-app suite + `Lakr233/FlowDown` iOS & Mac Catalyst + `Lakr233/MuseAmp` iOS & Mac Catalyst — covering LaunchDaemons, CLI tools, Widgets, FileProvider/Translation extensions, `mlx-swift` Metal shaders, `llama.cpp`, Tree-sitter/Runestone C submodules, binary `.xcframework`s, Liquid Glass `AppIcon.icon` via `icontool`, `Assets.car` via `actool`, and `WebUI` via `pnpm`/`npm` + `sips`) compiled cleanly on free public 4-core `ubuntu-24.04-arm` runners (**77–83 GB free** remaining on the 145 GB root disk):

| App | Repo & Target | Release `xcodebuild` | Build Time | Verified Output (`arm64`) | Host Unit Tests / Lint |
|---|---|---|---:|---|---|
| **Inspector** | `owngoal-dev/Inspector` (iOS) | **PASS** | 77s | `Inspector.app`, `inspectord`, `inspector` (`sdk 27.1`) | 3/4 harnesses pass; 1 container-mirror `stat` check fails |
| **Xrash** | `owngoal-dev/Xrash` (iOS) | **PASS** | 202s | `Xrash.app`, `xrashd`, `libarchive.framework` (`sdk 27.1`) | 95 XCTests pass; `SymbolStoreTests` 6.8 GB dyld cache scan times out |
| **iGhostVT** | `owngoal-dev/iGhostVT` (iOS) | **PASS** | 336s | `iGhostVT.app`, `iGhostVTWidgets.appex` (`sdk 27.1`) | 9/10 standalone harnesses + 820+ `ok` checks pass |
| **Fila** | `owngoal-dev/Fila` (iOS) | **PASS** | 370s | `Fila.app` + `WebUI` + `libarchive.framework` (`sdk 27.1`) | **744 / 782 (95.1%)** `FilaKit` tests pass (11/14 targets 100%) |
| **Irisin** | `Lakr233/Irisin` (iOS) | **PASS** | 408s | `irisin.app`, `irisind`, `irisin-install`, `irisin-cli`, `WebUI` (`sdk 27.1`) | **`AptRepository` 214/214 (100%)**, **`IrisinWeb` 18/18 (100%)** |
| **Apelin** | `owngoal-dev/Apelin` (iOS) | **PASS** | 964s | `Apelin.app` + `libarchive`/`libgit2` + Runestone/submodules (`sdk 27.1`) | Python **25/25**, **`ApelinFormats` 26/26**, **`ApelinToolchain` 24/24**, **`ApelinDiagnostics` 33/33** (all 100%) |
| **MuseAmp** | `Lakr233/MuseAmp` (iOS + Mac Catalyst) | **PASS** (2/2) | 234s / 146s | `MuseAmp.app` iOS (`sdk 27.1`) & Mac Catalyst (`sdk 27.0`) + `AppIcon.icon` | **304 / 304 (100%)** (`MuseAmpDatabaseKit` 172, `MuseAmpPlayerKit` 95, `SubsonicClientKit` 37) |
| **FlowDown** | `Lakr233/FlowDown` (iOS + Mac Catalyst) | **PASS** (2/2) | 795s / 704s | `FlowDown.app` iOS & Mac Catalyst + `mlx-swift` Metal shaders + extensions | **100% PASS** (`make lint` 16/16 + `Storage` + `Logger` 8/8 + `FlowDownModelExchange` 4/4) |

**Guest Networking Smoke Test (`test-guest-network.yml`, Run `#51954815351`)**: **5/5 PASS** (`curl` HTTPS, `python3 urllib` HTTPS, `git clone` HTTPS, Apple Foundation `URLSession` via `Network.framework` + `trustd`, and online `swift run` fetching & building `swift-argument-parser` live inside the guest).

### Known Guest / Kernel Boundaries for Unit Tests

While **iOS Release `xcodebuild` is 6/6 green**, strict OS-level macOS host unit tests occasionally expose expected differences between Linux ext4 + `ikernel` and a physical APFS/XNU Mac:

- **Filesystem semantics (ext4 vs APFS)**: BSD `chflags` (`UF_IMMUTABLE`), macOS ACLs (`acl_get_file`), sparse-file hole cloning (`clonefile`), and atomic `renamex_np(RENAME_SWAP)` are not supported on Linux ext4.
- **Guest UID (`root`)**: Tests run as `root` inside `ikernel`, so tests expecting `EACCES` on `000` / read-only directories or non-root `st_uid` ownership fail.
- **Headless / no GPU**: AVFoundation / VideoToolbox / CoreMedia frame extraction tests fail without WindowServer/GPU services.
- **Kernel edge cases**: `EVFILT_VNODE` `NOTE_DELETE` (`Apelin` `ExecutableWatch`), `/dev` `getattrlistbulk`, multi-peer PTY backpressure, and `MachOKit` scanning the 6.8 GB `dyld_shared_cache_arm64e`.

## Repository Layout

- `action.yml`: Composite GitHub Action for any `ubuntu-24.04-arm` workflow.
- `.github/workflows/reusable-xcodebuild.yml`: Reusable `workflow_call` template.
- `.github/workflows/test-guest-network.yml`: Transparent guest DNS + HTTPS + `git` + `URLSession` + online SwiftPM smoke test.
- `.github/workflows/owngoal-six-suite.yml`: 6-way parallel OwnGoal verification matrix (`Inspector`, `Xrash`, `iGhostVT`, `Fila`, `Irisin`, `Apelin`).
- `.github/workflows/flowdown-museamp.yml`: iOS + Mac Catalyst build & test suite for `Lakr233/FlowDown` and `Lakr233/MuseAmp`.
- `scripts/setup-idroid-macos.sh` + `scripts/configure-headless-launchd.sh` + `patches/fwprep-headless-macos.py` + `scripts/fetch-macos-firmware.py`: builds `ikernel` + headless-pruned `fwprep`, fetches macOS 27.2.1 IPSW members via HTTP Range from Apple CDN, unpacks a pruned headless rootfs, and configures headless `/sbin/launchd`.
- `scripts/fetch-toolchain.sh`: streams and activates the Xcode toolchain (`release` / `url` / `xcfetch`).
- `scripts/setup-guest-network.sh`: builds `/usr/libexec/idroid-dns` inside `ikernel`, registers `dev.idroid.dns` via `fwprep job`, and syncs the Linux host CA bundle.
- `scripts/prepare-swiftpm-offline.py`: generic Linux host-side SwiftPM checkout + recursive git submodule init + binary `.xcframework` extraction + local `Packages/*/.build` population + `WebUI` build (`pnpm`/`npm`, delegating `/usr/bin/sips` to `ikernel`).
- `scripts/run-xcodebuild-linux.sh`: reusable Linux step wrapper that boots headless `/sbin/launchd` inside `ikernel`, forwards proxy/CA env vars, waits for guest DNS readiness, streams logs, and returns the exact exit code.
