# Inspect Darwin artifacts in an existing Linux job

Use a reviewed commit for REF. Run after packaging, before uploading artifacts.
These checks inspect files without installing an Apple SDK or executing the app.

```yaml
- uses: owngoal-dev/xcodebuild-linux-action-arm64/actions/verify@REF
  with:
    path: dist/Demo.app
    arches: arm64,x86_64
    nested-arches: 'true'
    require-signed: 'true'
- uses: owngoal-dev/xcodebuild-linux-action-arm64/actions/verify@REF
  with:
    path: dist/Demo.app/Contents/MacOS/Demo
    check-linkage: 'true'
    expect-entitlements: ci/required.plist
```

The first step checks bundle structure and required architectures, including
helpers. The second checks the main executable's direct dependency paths and
relative RPATHs, then compares the required top-level plist values with the
embedded XML entitlements of every slice. Omit expect-entitlements for apps
without entitlements. Keep native checks for certificate trust, Gatekeeper,
runtime loading and behavior.
