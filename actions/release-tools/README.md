# SDK-free release tools

Use this on Linux when the compiler already emits Darwin binaries, or
when a previous job has provided them. Requires Python 3.11+ and LLVM
with llvm-lipo on PATH or in a supported versioned location. The action
exposes lipo under the name expected by tools such as GoReleaser.
It uses the existing rcodesign discovery and checksum-verified download
logic by default. Use a trusted runner and PATH for release jobs.

For a pure Go package, set up Go first and run both targets in one job.
Replace REF with a reviewed commit.

```yaml
- uses: owngoal-dev/xcodebuild-linux-action-arm64/actions/release-tools@REF
  with:
    install-rcodesign: 'false'
- name: Build universal CLI
  env:
    GOOS: darwin
    CGO_ENABLED: '0'
  run: |
    GOARCH=amd64 go build -o tool-amd64 ./cmd/tool
    GOARCH=arm64 go build -o tool-arm64 ./cmd/tool
    lipo -create tool-amd64 tool-arm64 -output tool
    lipo -verify_arch x86_64 arm64 tool
```

Sign the final executable after merging. The action does not import
credentials, sign artifacts or emulate Apple's codesign or notarytool.
Use actions/setup for CGO or Apple framework headers. Cross-compilation
does not run Darwin tests.
