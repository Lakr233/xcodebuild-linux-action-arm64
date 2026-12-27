# xcodebuild-linux-action-arm64

Build, sign, notarize, and package Apple apps on Linux GitHub Actions runners — with **zero macOS runners** and **zero redistributed Apple SDK files**.

This repository provides two complementary capabilities:

| Action | Runners | Best For |
| --- | --- | --- |
| [`actions/setup`](actions/setup/action.yml) + [`actions/package`](actions/package/action.yml) | `ubuntu-24.04` & `ubuntu-24.04-arm` | Fast native macOS cross-compilation (C/C++/ObjC/CMake/Meson, Rust, Go CGO, Zig), bottom-up `rcodesign` signing, Apple Notary API notarization, UDIF `.dmg`, Flat `.pkg`, `.xcframework`, `.dSYM`, and static artifact verification. |
| Root [`action.yml`](action.yml) (iDroid) | `ubuntu-24.04-arm` | Full headless Apple `xcodebuild` & `swift test` inside `tiann/iDroid` (Xcode 27.3, `iPhoneOS`, `MacOSX`, `Metal.xctoolchain`, `ictool`, transparent guest networking). |

---

## 1. Fast Linux Cross-Compile, Sign & Package (`actions/setup` + `actions/package`)

Clean-room, zero-npm-dependency (`node24` + Python stdlib) toolchain with guaranteed `post:` scrubbing of ephemeral staged Apple SDKs and temporary `.p12` / Notary API keys.

### Quickstart (Rust / Go CGO / CMake / Objective-C -> Signed `.app` + `.dmg` + `.pkg`)

```yaml
jobs:
  build-macos:
    runs-on: ubuntu-24.04 # or ubuntu-24.04-arm
    steps:
      - uses: actions/checkout@v4

      - uses: dtolnay/rust-toolchain@stable
        with:
          targets: aarch64-apple-darwin,x86_64-apple-darwin

      - uses: owngoal-dev/xcodebuild-linux-action-arm64/actions/setup@main
        with:
          accept-apple-sdk-license: "true"

      - run: |
          cargo build --release --target aarch64-apple-darwin
          cargo build --release --target x86_64-apple-darwin

      - uses: owngoal-dev/xcodebuild-linux-action-arm64/actions/package@main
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

### What `actions/setup` Provides

- **On-the-fly Apple CLT SDK** (`MacOSX.sdk` + `libclang_rt.osx.a`): streamed directly from Apple's public Software Update CDN (`accept-apple-sdk-license: "true"`), or loaded from `sdk-archive-url` / `local-sdk-path`. Ephemeral SDK files are automatically scrubbed by `dist/post.mjs` on teardown.
- **Pin a custom SDK archive**: set `sdk-archive-sha256` (CLI: `--sdk-archive-sha256`) to a trusted 64-digit hex digest alongside `sdk-archive-url`. Each pinned run downloads the archive, checks it before extraction, and uses a fresh directory instead of reusing an unpacked SDK. Omit `local-sdk-path` when pinning.
- **LLVM + `ld64.lld` + `rcodesign` + `codesign` shim**:
  - `macos-arm64-clang`, `macos-arm64-clang++`, `macos-x86_64-clang`, `macos-x86_64-clang++`, `macos-ld64-{arm64,x86_64}`, `macos-{ar,ranlib,strip,lipo,dsymutil}`
  - `macos-go-arm64` / `macos-go-x64` (`CGO_ENABLED=1` with automatic `-ldflags=-w` for `__LINKEDIT` hygiene)
  - `codesign` shim translating common `codesign(1)` invocations to `rcodesign`
  - Exported env & toolchain files: `SDKROOT`, `MACOSX_SDKROOT`, `CARGO_TARGET_*_LINKER`, `CC_*`, `BINDGEN_EXTRA_CLANG_ARGS_*`, `CMAKE_TOOLCHAIN_MACOS_{ARM64,X64}`, `MESON_CROSS_MACOS_{ARM64,X64}`, `ZIG_MACOS_SDK_ARGS`

### What `actions/package` Provides

- **Bundles**: `.app`, audio/video plugins (`bundle-type: "plugin"`, e.g. `.vst3` / `.clap` / `.component` / `.bundle`), `.framework`, or pre-built `app-bundle`.
- **Thin or Universal**: thin split `arm64`/`x64` outputs by default; set `universal: "true"` to merge via `llvm-lipo`.
- **Icons & Debug Symbols**: pure-Python PNG -> `.icns` encoder, `dsymutil` `.dSYM.zip` extraction, and `llvm-strip -x`.
- **Signing & Notarization**: recursive `0755` permission fix + strict bottom-up `rcodesign` signing (`adhoc` or Developer ID `.p12` with Hardened Runtime & timestamp) + Apple Notary API (`notarize: "true"`).
- **Zero-dependency Linux Packagers**:
  - Pure-Python HFS+ compressed UDIF (`UDZO`) `.dmg` (with `/Applications` symlink, no kernel `mount` required)
  - Pure-Python Apple Product Archive Flat `.pkg` (`XAR` + `Distribution` + `PackageInfo` + `odc cpio.gz` + `BOMStore`)
  - Pure-Python `.xcframework` + `.xcframework.zip` + SHA-256 checksum
- **Built-in Verifier**: validates Mach-O headers/arches, `__LINKEDIT` placement, `LC_CODE_SIGNATURE` bounds + `rcodesign verify`, `Info.plist`, UDIF `koly`/`mish`, XAR/BOM/CPIO, and XCFramework slices.

---

## 2. Headless Apple `xcodebuild` & `swift test` via iDroid (`action.yml`)

Runs unmodified **Xcode 27.3 (`27C47`)** (`iPhoneOS 27.3`, `MacOSX 27.3`, `Metal.xctoolchain`, `ictool`) on `ubuntu-24.04-arm` via [`tiann/iDroid`](https://github.com/tiann/iDroid) with transparent guest networking (`curl`, `git`, `URLSession`, SwiftPM).

```yaml
jobs:
  build:
    runs-on: ubuntu-24.04-arm
    steps:
      - uses: actions/checkout@v4

      - uses: owngoal-dev/xcodebuild-linux-action-arm64@main
        with:
          prepare-swiftpm: "true"
          command: |
            xcodebuild -scheme MyApp -configuration Release \
              -destination 'generic/platform=iOS' \
              -derivedDataPath /work/workspace/build/dd \
              -clonedSourcePackagesDirPath /work/SourcePackages \
              -disableAutomaticPackageResolution -skipPackageUpdates \
              -skipMacroValidation -skipPackagePluginValidation \
              CODE_SIGNING_ALLOWED=NO CODE_SIGNING_REQUIRED=NO CODE_SIGN_IDENTITY="" build
```

Your repository is mounted at `/work/workspace` inside the guest, so Linux steps (including `actions/package` for signing/DMG/pkg/xcframework) and macOS `xcodebuild` steps share files directly.

### Multi-step iDroid Usage

```yaml
- id: xcode
  uses: owngoal-dev/xcodebuild-linux-action-arm64@main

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
| `toolchain-tag` | `"toolchain-xcode-27.3"` | Toolchain tag in [Releases](https://github.com/owngoal-dev/xcodebuild-linux-action-arm64/releases). |
| `timeout` | `"1500"` | Timeout in seconds for `command`. |

---

## License

Released under the [MIT License](LICENSE). Zero Apple proprietary binaries or SDK files are committed to or redistributed by this repository; setting `accept-apple-sdk-license: "true"` confirms acceptance of Apple's Xcode and Apple SDKs Agreement.
