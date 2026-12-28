# xcodebuild-linux-action-arm64

[![Cross-Compile E2E](https://github.com/owngoal-dev/xcodebuild-linux-action-arm64/actions/workflows/test-macos-cross.yml/badge.svg)](https://github.com/owngoal-dev/xcodebuild-linux-action-arm64/actions/workflows/test-macos-cross.yml)
[![Guest Network CI](https://github.com/owngoal-dev/xcodebuild-linux-action-arm64/actions/workflows/test-guest-network.yml/badge.svg)](https://github.com/owngoal-dev/xcodebuild-linux-action-arm64/actions/workflows/test-guest-network.yml)
[![Release](https://img.shields.io/github/v/release/owngoal-dev/xcodebuild-linux-action-arm64?display_name=tag)](https://github.com/owngoal-dev/xcodebuild-linux-action-arm64/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Build, sign, notarize, verify, and package Apple apps directly on Linux GitHub Actions runners — with **zero macOS runners**, **zero redistributed Apple SDK files**, and **zero npm dependencies**.

This repository combines two complementary toolchains:

| Entrypoint | Runners | Best For |
| --- | --- | --- |
| [`actions/setup`](actions/setup/action.yml) + [`actions/package`](actions/package/action.yml) | `ubuntu-24.04` & `ubuntu-24.04-arm` | Fast Linux-native macOS cross-compilation (Rust, Go CGO, C/C++/ObjC via CMake/Meson, Zig), bottom-up `rcodesign` signing, Apple Notary API notarization, pure-Python UDIF `.dmg`, Flat `.pkg`, `.xcframework`, `.dSYM.zip`, `.icns`, and Mach-O/signature verification. |
| Root [`action.yml`](action.yml) & [`reusable-xcodebuild.yml`](.github/workflows/reusable-xcodebuild.yml) | `ubuntu-24.04-arm` | Full headless Apple `xcodebuild` & `swift test` inside [`tiann/iDroid`](https://github.com/tiann/iDroid) (Xcode 27.3, `iPhoneOS`, `MacOSX`, `Metal.xctoolchain`, `ictool`, transparent guest networking). |

---

## 1. Fast Linux Cross-Compile, Sign & Package (`actions/setup` + `actions/package`)

Clean-room `node24` + Python standard library implementation with a guaranteed `post:` hook ([`dist/post.mjs`](dist/post.mjs)) that unconditionally scrubs ephemeral staged Apple SDKs and temporary `.p12` / Notary API keys at job teardown.

### Quickstart — Rust (Thin Split or Universal `.dmg` + `.pkg` + `.dSYM`)

```yaml
jobs:
  build-macos:
    runs-on: ubuntu-24.04 # or ubuntu-24.04-arm
    steps:
      - uses: actions/checkout@v4

      - uses: dtolnay/rust-toolchain@stable
        with:
          targets: aarch64-apple-darwin,x86_64-apple-darwin

      - uses: owngoal-dev/xcodebuild-linux-action-arm64/actions/setup@v1
        with:
          accept-apple-sdk-license: "true"

      - run: |
          cargo build --release --target aarch64-apple-darwin
          cargo build --release --target x86_64-apple-darwin

      - uses: owngoal-dev/xcodebuild-linux-action-arm64/actions/package@v1
        with:
          app-name: MyApp
          bundle-id: com.example.myapp
          version: "1.0.0"
          arm64-binary: target/aarch64-apple-darwin/release/my-app
          x64-binary: target/x86_64-apple-darwin/release/my-app
          icon-path: assets/icon.png
          extract-dsym: "true"
          build-dmg: "true"
          build-pkg: "true"
```

Set `universal: "true"` to merge `arm64-binary` + `x64-binary` via `llvm-lipo` into a single Universal binary instead of thin per-arch packages.

### Other Build Ecosystems (after `actions/setup`)

- **C / C++ / Objective-C (CMake & Meson)**:
  ```bash
  cmake -S . -B build-arm64 -DCMAKE_TOOLCHAIN_FILE="$CMAKE_TOOLCHAIN_MACOS_ARM64" -DCMAKE_BUILD_TYPE=Release
  cmake --build build-arm64 --parallel

  meson setup build-meson --cross-file "$MESON_CROSS_MACOS_ARM64" --buildtype=release
  meson compile -C build-meson
  ```
- **Go CGO (`CGO_ENABLED=1`)**:
  ```bash
  # Automatically wires GOOS=darwin, CC/CXX, SDKROOT, and -ldflags=-w (keeps __LINKEDIT final for rcodesign)
  macos-go-arm64 build -o dist/app-arm64 .
  macos-go-x64 build -o dist/app-x64 .
  ```
- **Zig**:
  ```bash
  zig build -Dtarget=aarch64-macos.13.0 -Doptimize=ReleaseFast -- $ZIG_MACOS_SDK_ARGS
  ```

### Plugins (`.vst3` / `.clap` / `.bundle`), `.xcframework`, Signing & Notarization

```yaml
- uses: owngoal-dev/xcodebuild-linux-action-arm64/actions/package@v1
  with:
    app-name: MySynth
    bundle-id: com.example.mysynth.vst3
    version: "1.0.0"
    bundle-type: "plugin"
    bundle-extension: ".vst3"
    arm64-binary: build-arm64/libmysynth.dylib
    build-dmg: "false"
    build-pkg: "true" # defaults to /Library/Audio/Plug-Ins/VST3 for .vst3
    build-xcframework: "true"
    xcframework-name: MySDK.xcframework
    xcframework-slices: |
      build-arm64/libmysynth.dylib;headers=include;platform=macos
    codesign-identity: "Developer ID Application: Example Inc (TEAMID1234)"
    p12-base64: ${{ secrets.MACOS_P12_BASE64 }}
    p12-password: ${{ secrets.MACOS_P12_PASSWORD }}
    installer-p12-base64: ${{ secrets.MACOS_INSTALLER_P12_BASE64 }}
    installer-p12-password: ${{ secrets.MACOS_INSTALLER_P12_PASSWORD }}
    notarize: "true"
    app-store-connect-key-id: ${{ secrets.ASC_KEY_ID }}
    app-store-connect-issuer-id: ${{ secrets.ASC_ISSUER_ID }}
    app-store-connect-private-key: ${{ secrets.ASC_PRIVATE_KEY_P8 }}
```

### Architecture & Built-in Verification

- **Apple CLT Streaming Fetcher ([`cross_macos/apple_clt.py`](cross_macos/apple_clt.py))**: parses Apple Software Update catalogs, XAR TOC, PBZX, and selective CPIO in pure Python to extract only `MacOSX.sdk` + `libclang_rt.osx.a`. Default `sdk-version: "latest-universal"` picks the newest CLT carrying universal `arm64` + `x86_64` `clang_rt`.
- **Zero-Mount Linux Packagers**:
  - **UDIF `.dmg` ([`cross_macos/dmg.py`](cross_macos/dmg.py))**: pure-Python read-only HFS+ filesystem (multi-level Catalog B-tree, symlinks including `/Applications`, `0755` permissions) wrapped in APM + zlib-compressed UDIF (`UDZO`) with CRC-32 `koly`/`mish` tables.
  - **Flat `.pkg` ([`cross_macos/pkg.py`](cross_macos/pkg.py))**: pure-Python Apple Product Archive (`XAR` v1 + `Distribution` + `PackageInfo` + `odc` `cpio.gz` + `BOMStore` v1 + optional `preinstall`/`postinstall` scripts).
  - **`.xcframework` ([`cross_macos/xcframework.py`](cross_macos/xcframework.py))** & **`.icns` ([`cross_macos/icns.py`](cross_macos/icns.py))**: pure-Python slice bundler (with `.zip` + SHA-256) and PNG -> ICNS encoder.
- **Verification ([`cross_macos/verify.py`](cross_macos/verify.py))**: validates Mach-O headers/arches, `__LINKEDIT` final-segment invariant, `LC_CODE_SIGNATURE` embedded `CSMAGIC_EMBEDDED_SIGNATURE` (`0xFADE0CC0`) + `CodeDirectory` (`0xFADE0C02`), `_CodeSignature/CodeResources`, `rcodesign print-signature-info`, `Info.plist`, UDIF `koly`/`mish`, Flat `.pkg` XAR/BOM/CPIO, and `.xcframework` slices.
- **Local CLI**: every step can also run directly via `python3 -m cross_macos setup|package|sign|notarize|verify --help`.
- **SDK-free standalone CLI workflow**: pure Go (`CGO_ENABLED=0`) or prebuilt Darwin executables can use `actions/setup` with `skip-sdk: "true"` (exposes `lipo` and optional `rcodesign` without downloading an Apple SDK) followed by `actions/package` with `bundle-type: "binary"` (universal merge, staged signing without modifying source binaries, `.zip`/`.tar.gz` archiving, optional Flat `.pkg` into `/usr/local/bin`, and non-stapled `.zip` notarization).
- **Relocatable executables**: pass `--check-linkage` to `verify path/to/App.app/Contents/MacOS/App` to flag non-relative RPATHs and unresolved direct LC_LOAD_DYLIB entries per slice. The check permits /usr/lib and /System/Library, expands executable/loader-relative paths and searches the executable’s RPATHs. It does not model transitive loads, weak links or runtime dyld behavior.
- **Standalone binaries**: run `python3 -m cross_macos verify dist/tool --arches arm64,x86_64` on Linux to require both slices of a universal executable or dylib. Add `--require-signed` to check embedded signature structure in each slice. This does not validate certificate trust, notarization or runtime behavior.

### Verify an existing binary on Ubuntu

With Python 3.11+ and no SDK setup, check a downloaded artifact in its own job. Signature checks inspect structure only.

```yaml
- uses: owngoal-dev/xcodebuild-linux-action-arm64/actions/verify@v1
  with:
    path: dist/tool
    arches: arm64,x86_64
    require-signed: "true"
```

### `actions/setup` Inputs & Outputs

| Input | Default | Description |
| --- | --- | --- |
| `skip-sdk` | `"false"` | Provision only `lipo` (and optional `rcodesign` / `codesign` shim) without downloading or accepting an Apple SDK. |
| `install-rcodesign` | `"true"` | Install `rcodesign` (set `"false"` with `skip-sdk: "true"` when only `lipo` is needed). |
| `accept-apple-sdk-license` | `"false"` | Confirm acceptance of Apple's Xcode & SDKs Agreement to stream `MacOSX.sdk` from Apple CDN. |
| `sdk-version` | `"latest-universal"` | `"latest-universal"` (newest `arm64+x86_64` CLT), `"latest"`, or major version (`"26"`, `"15"`, `"27"`). |
| `sdk-cache-dir` | `RUNNER_TEMP/macos-cross-sdk` | Cache root. Each custom archive URL or CLT version selector gets a separate subdirectory. Existing unscoped entries are ignored. Mutable URLs still need a SHA-256 pin for integrity. |
| `sdk-archive-url` | `""` | Custom `.tar.zst`/`.tar.xz`/`.tar.gz`/`.zip` URL containing `MacOSX.sdk`. |
| `sdk-archive-sha256` | `""` | Expected 64-hex-digit SHA-256 of `sdk-archive-url` (CLI: `--sdk-archive-sha256`). Downloads into an isolated directory and verifies before extraction; omit `local-sdk-path`. |
| `local-sdk-path` | `""` | Pre-staged local `MacOSX.sdk` directory. |
| `deployment-target` | `"13.0"` | Default `MACOSX_DEPLOYMENT_TARGET`. |
| `rcodesign-version` | `"0.29.0"` | `apple-codesign` (`rcodesign`) release version (SHA-256 verified). |
| `install-codesign-shim` | `"true"` | Put `codesign` shim on `PATH` backed by `rcodesign`. |
| `scrub-sdk-on-post` | `"true"` | Wipe ephemeral staged SDK directory in `post:` teardown. |

Key outputs & exported env vars: `sdk-path` (`SDKROOT`, `MACOSX_SDKROOT`), `sdk-version`, `clang-rt-path` (`APPLE_CLANG_RT_OSX`), `lipo-path`, `rcodesign-path`, `codesign-shim-path`, `bin-dir` (added to `PATH`: `lipo`, `macos-{arm64,x86_64}-clang{,++}`, `macos-ld64-{arm64,x86_64}`, `macos-go-{arm64,x64}`, `macos-{ar,ranlib,strip,lipo,dsymutil}`), `cmake-toolchain-{arm64,x64}`, `meson-cross-{arm64,x64}`, `CARGO_TARGET_*_LINKER`, `CC_*`, `BINDGEN_EXTRA_CLANG_ARGS_*`, `ZIG_MACOS_SDK_ARGS`.

### `actions/package` Inputs & Outputs

| Input | Default | Description |
| --- | --- | --- |
| `app-name` / `bundle-id` | *(app-name required)* | Bundle/executable stem and reverse-DNS `CFBundleIdentifier` (`bundle-id` optional for `bundle-type: "binary"` unless `build-pkg: "true"`). |
| `version` / `build-number` / `min-macos-version` | `"1.0.0"` / `version` / `"13.0"` | `Info.plist` version and minimum macOS metadata. |
| `bundle-type` / `bundle-extension` | `"app"` / auto | `"app"` (`.app`), `"plugin"` (`.vst3`, `.clap`, `.component`, `.bundle`), `"framework"`, or `"binary"` (standalone CLI executable). |
| `arm64-binary` / `x64-binary` / `universal` | `""` / `""` / `"false"` | Input Mach-O binaries; split thin outputs by default or merge via `llvm-lipo`. |
| `app-bundle` / `resources-dir` / `icon-path` / `info-plist-extra` | `""` | Pre-built bundle input, extra resources, `.png`/`.icns` icon, and an XML or binary plist dictionary. With `app-bundle`, supply resources and plist changes in the prebuilt bundle itself. Passing `resources-dir` or `info-plist-extra` with it fails. For bundles built from binaries, top-level plist keys override generated values. An unreadable or invalid input fails packaging. |
| `strip-symbols` / `extract-dsym` | `"true"` / `"false"` | Extract `.dSYM.zip` before `llvm-strip -x`. |
| `archive-format` | disabled | Set `zip` or `tar.gz` to archive each bundle after signing. The bundle is the top-level entry. Unix permissions and symlinks are preserved. Outputs `archive-paths` and `archive-checksums` contain one path and SHA-256 per line in matching order. Updater-specific signing and manifests remain separate. DMG and PKG notarization does not notarize these archives. |
| `build-dmg` / `dmg-out` | `"true"` / auto | Build pure-Python HFS+ UDIF (`UDZO`) `.dmg`. |
| `frameworks-dir` | `""` | Embed a directory of dynamic `.framework` bundles and `.dylib` files in a generated app’s `Contents/Frameworks` before signing. Relative links must stay inside the directory. Each library must include all requested architectures. Configure install names and runpaths when linking. For prebuilt apps, embed dependencies before passing `app-bundle`. |
| `build-pkg` / `pkg-install-location` / `pkg-scripts-dir` | `"false"` / auto / `""` | Build pure-Python Flat `.pkg` installer. |
| `xcframework-slices` option | optional | Append `;modulemap=path/to/custom.modulemap` to a slice with `;headers=include` to install Headers/module.modulemap. Omit when already present. |
| `build-xcframework` / `xcframework-name` / `xcframework-slices` | `"false"` / auto / `""` | Build `.xcframework` + `.zip` + SHA-256 checksum. |
| `codesign-identity` / `p12-base64` / `p12-password` / `entitlements` / `hardened-runtime` / `timestamp` | `"adhoc"` / `""` / ... | Bottom-up `rcodesign` signing (`"adhoc"`, `"none"`, or Developer ID `.p12`). |
| `p12-file` / `installer-p12-file` | empty | Use caller-managed certificate files instead of the corresponding Base64 inputs. Password inputs are unchanged. Keep files outside the workspace and remove them after signing. |
| `installer-identity` / `installer-p12-base64` / `installer-p12-password` | `""` | Optional Developer ID Installer `.p12` for Flat `.pkg`. |
| `notarize` / `app-store-connect-{key-id,issuer-id,private-key,api-key-file}` | `"false"` / `""` | Apple Notary API submission + stapling (or wait-only without stapling for standalone binary `.zip` archives). |
| `verify` / `out-dir` | `"true"` / `"dist-macos"` | Structural/Mach-O/signature verification and artifact output directory. |

Outputs: `app-path`, `app-paths`, `binary-path`, `binary-paths`, `archive-paths`, `archive-checksums`, `notary-submission-ids`, `dmg-paths`, `dmg-arm64-path`, `dmg-x64-path`, `dmg-universal-path`, `pkg-paths`, `dsym-paths`, `xcframework-path`, `xcframework-zip-path`, `xcframework-checksum`.

---

## 2. Headless Apple `xcodebuild` & `swift test` via iDroid (`action.yml`)

Runs unmodified **Xcode 27.3 (`27C47`)** (`iPhoneOS 27.3`, `MacOSX 27.3`, `Metal.xctoolchain`, `ictool`) on `ubuntu-24.04-arm` via [`tiann/iDroid`](https://github.com/tiann/iDroid) with transparent guest networking (`curl`, `git`, `URLSession`, SwiftPM).

```yaml
jobs:
  build:
    runs-on: ubuntu-24.04-arm
    steps:
      - uses: actions/checkout@v4

      - uses: owngoal-dev/xcodebuild-linux-action-arm64@v1
        with:
          prepare-swiftpm: "true"
          command: |
            xcodebuild -scheme MyApp -configuration Release \
              -destination 'generic/platform=iOS' \
              -derivedDataPath /work/workspace/build/dd \
              -clonedSourcePackagesDirPath /work/SourcePackages \
              -disableAutomaticPackageResolution -skipPackageUpdates \
              -skipMacroValidation -skipPackagePluginValidation \
              CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO CODE_SIGNING_IDENTITY="" build
```

Your repository is mounted at `/work/workspace` inside the guest, so Linux steps (including [`actions/package`](actions/package/action.yml) with `app-bundle:` to sign and package `.dmg`/`.pkg`/`.xcframework`) and macOS `xcodebuild` steps share files directly.

### Multi-step iDroid Usage

```yaml
- id: xcode
  uses: owngoal-dev/xcodebuild-linux-action-arm64@v1

- run: |
    "${{ steps.xcode.outputs.runner }}" \
      --root "${{ steps.xcode.outputs.root }}" \
      --ikernel "${{ steps.xcode.outputs.ikernel }}" \
      -- /bin/bash -c 'cd /work/workspace && swift test'
```

### Root Action Inputs

| Input | Default | Description |
| --- | --- | --- |
| `command` | `""` | Command to run inside the macOS guest. |
| `prepare-swiftpm` | `"false"` | Pre-fetch SwiftPM deps, submodules & binary `.xcframework`s on Linux. |
| `enable-network` | `"true"` | Enable guest DNS (`idroid-dns`), host CA sync & proxy forwarding. |
| `toolchain-mode` | `"release"` | `release`, `url`, or `xcfetch`. |
| `toolchain-cache-dir` | `""` | Optional private local cache directory for SHA-256-pinned compressed toolchain archives only. |
| `toolchain-sha256` | `""` | Trusted SHA-256 of the compressed primary archive in release or URL mode. |
| `toolchain-extras-sha256` | `""` | Independent SHA-256 of the optional release extras. Pin both archives to verify both. Each pinned asset needs temporary disk space for one compressed download before extraction. Unpinned assets stream as usual. |
| `toolchain-tag` | `"toolchain-xcode-27.3"` | Toolchain tag in [Releases](https://github.com/owngoal-dev/xcodebuild-linux-action-arm64/releases). |
| `timeout` | `"1500"` | Timeout in seconds for `command`. |

### Persistent Linux runners

Give concurrent jobs distinct work directories. Disk reclamation runs only on GitHub-hosted runners. The reusable workflow unmounts the guest workspace after use. For the root composite action, add this final step after all guest commands (assuming step ID `xcode`):

```yaml
- if: always() && steps.xcode.outputs.cleanup != ''
  env:
    CLEANUP: ${{ steps.xcode.outputs.cleanup }}
  run: bash "$CLEANUP"
```

The helper checks the recorded mount ID. A killed runner may still require operator cleanup.

### Notes

- **iDroid Toolchains** are synced weekly from `MiniMillionaire/macos-image` and published as `zstd` archives in [Releases](https://github.com/owngoal-dev/xcodebuild-linux-action-arm64/releases).
- **iDroid Limitations**: runs headless as `root` on Linux `ext4` (no GPU/WindowServer, APFS `chflags`/`clonefile`, or macOS ACLs). Build with `CODE_SIGNING_ALLOWED=NO` inside iDroid, then sign/package on Linux with `actions/package` (`rcodesign`), `ldid`, or `dpkg-deb`.

---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md) for scope boundaries, security invariants, PR queue limits, and review criteria.

## License

Released under the [MIT License](LICENSE). Zero Apple proprietary binaries or SDK files are committed to or redistributed by this repository; setting `accept-apple-sdk-license: "true"` confirms acceptance of the [Apple Xcode and Apple SDKs Agreement](https://www.apple.com/legal/sla/docs/xcode.pdf).
