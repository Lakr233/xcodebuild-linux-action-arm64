# Apple `xcodebuild` on ARM64 Linux (`ubuntu-24.04-arm`) via `iDroid`

Run unmodified Apple `xcodebuild` (Xcode 27.0 + iPhoneOS 27.1 SDK) natively on GitHub Actions **`ubuntu-24.04-arm`** via [`tiann/iDroid`](https://github.com/tiann/iDroid) — no macOS runner, no Custom Image, no `ikernel` patches.

Verified end-to-end on standard 2-core `ubuntu-24.04-arm` compiling the full [`Lakr233/Irisin`](https://github.com/Lakr233/Irisin) iOS app (`irisin.app`, `irisind`, `irisin-install`, `irisin-cli`, `Assets.car`, `WebUI`, `dSYM`) in **7m00s** of `xcodebuild` time (**16m17s** total cold start).

## Quick Start (Composite Action Step)

Your repository checked out via `actions/checkout` is automatically bind-mounted at `/work/workspace` inside the macOS guest:

```yaml
jobs:
  build-ios:
    runs-on: ubuntu-24.04-arm
    steps:
      - uses: actions/checkout@v4

      - name: Build with Apple xcodebuild on ARM64 Linux
        uses: Lakr233/xcodebuild-linux-action-arm64@main
        with:
          command: |
            xcodebuild \
              -project MyApp.xcodeproj \
              -scheme MyApp \
              -configuration Release \
              -destination 'generic/platform=iOS' \
              -derivedDataPath /work/dd \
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

      - name: Run xcodebuild
        run: |
          "${{ steps.xcode.outputs.runner }}" \
            --root "${{ steps.xcode.outputs.root }}" \
            --ikernel "${{ steps.xcode.outputs.ikernel }}" \
            -- /bin/sh -c 'cd /work/workspace && xcodebuild -version && xcodebuild -list'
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

## Toolchain Modes (`with.toolchain-mode`)

| Mode | Description |
|---|---|
| `release` (default) | Streams a pre-trimmed `Xcode.app + SDK + first-launch PrivateFrameworks` `.tar.zst` bundle from a GitHub Release (`toolchain-repo` / `toolchain-tag` / `toolchain-asset`). |
| `url` | Streams a `.tar.zst` bundle from any direct HTTPS `toolchain-url` (e.g. Cloudflare R2 / S3 / Azure Blob). |
| `xcfetch` | Fetches official `Xcode.xip` directly from Apple Developer CDN using [`lbr77/xcfetch`](https://github.com/lbr77/xcfetch) + [`saagarjha/unxip`](https://github.com/saagarjha/unxip) (requires `xcfetch-cookies-b64`). |

## Repository Layout

- `action.yml`: Composite GitHub Action for any `ubuntu-24.04-arm` workflow.
- `.github/workflows/reusable-xcodebuild.yml`: Reusable `workflow_call` template.
- `.github/workflows/linux-xcodebuild.yml`: Full `Lakr233/Irisin` end-to-end demo workflow.
- `scripts/setup-idroid-macos.sh` + `patches/fwprep-headless-macos.py` + `scripts/fetch-macos-firmware.py`: builds `ikernel` + headless-pruned `fwprep`, downloads macOS 27.2.1 IPSW members via HTTP Range from Apple CDN, unpacks a pruned headless rootfs, and configures headless `/sbin/launchd` (without `WindowServer`).
- `scripts/fetch-toolchain.sh`: streams and activates the Xcode toolchain (`release` / `url` / `xcfetch`).
- `scripts/prepare-irisin-deps.py`: Linux host-side SwiftPM checkout + binary `.xcframework` extraction + `WebUI` build (delegating `/usr/bin/sips` to `ikernel`).
- `scripts/run-xcodebuild-linux.sh`: reusable Linux step wrapper that boots headless `/sbin/launchd` inside `ikernel`, streams guest logs, and returns the exact exit code.

## Notes

- Requires an ARM64 Linux host with LSE atomics & kernel ≥ 5.13 (`ubuntu-24.04-arm` and larger ARM64 runners satisfy this out of the box).
- For offline SwiftPM resolution inside the guest, pre-populate `SourcePackages` on the Linux host (see `scripts/prepare-irisin-deps.py`) and pass `-clonedSourcePackagesDirPath ... -disableAutomaticPackageResolution -skipPackageUpdates`.
- Code signing inside the guest is bypassed with `CODE_SIGNING_ALLOWED=NO`; sign artifacts natively on Linux with `ldid` or `rcodesign` (`apple-codesign`).
