# xcodebuild-linux-action-arm64

Run Apple `xcodebuild` and `swift test` on `ubuntu-24.04-arm` via [`tiann/iDroid`](https://github.com/tiann/iDroid).

Ships with **Xcode 27.3 (`27C47`)** (`iPhoneOS 27.3`, `MacOSX 27.3`, `Metal.xctoolchain`, `icontool`) and transparent guest networking (`curl`, `git`, `URLSession`, SwiftPM). No macOS runner or Apple ID required.

## Usage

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

Your repository is mounted at `/work/workspace` inside the guest, so Linux steps (`apt`, `node`, `dpkg-deb`, `ldid`) and macOS steps share files directly.

## Multi-step

Omit `command` to set up the environment once, then invoke the runner across steps:

```yaml
- id: xcode
  uses: owngoal-dev/xcodebuild-linux-action-arm64@main

- run: |
    "${{ steps.xcode.outputs.runner }}" \
      --root "${{ steps.xcode.outputs.root }}" \
      --ikernel "${{ steps.xcode.outputs.ikernel }}" \
      -- /bin/bash -c 'cd /work/workspace && swift test'
```

## Inputs

| Input | Default | Description |
|---|---|---|
| `command` | `""` | Command to run inside the macOS guest. |
| `prepare-swiftpm` | `"false"` | Pre-fetch SwiftPM deps, submodules & binary `.xcframework`s on Linux. |
| `enable-network` | `"true"` | Enable guest DNS (`idroid-dns`), host CA sync & proxy forwarding. |
| `toolchain-mode` | `"release"` | `release`, `url`, or `xcfetch`. |
| `toolchain-tag` | `"toolchain-xcode-27.3"` | Toolchain tag in [Releases](https://github.com/owngoal-dev/xcodebuild-linux-action-arm64/releases). |
| `timeout` | `"1500"` | Timeout in seconds for `command`. |

## Notes

- **Toolchains** are synced weekly from `MiniMillionaire/macos-image` and published as `zstd` archives in [Releases](https://github.com/owngoal-dev/xcodebuild-linux-action-arm64/releases).
- **Signing & packaging**: build with `CODE_SIGNING_ALLOWED=NO`; sign or package `.deb`/`.ipa` on Linux (`ldid`, `rcodesign`, `dpkg-deb`), and keep App Store notarization on macOS.
- **Limitations**: runs headless as `root` on Linux `ext4` (no GPU/WindowServer, APFS `chflags`/`clonefile`, or macOS ACLs).
