# Cross-build a SwiftPM CLI

Use a Linux Swift toolchain with two compatible, already installed single-target Darwin Swift SDKs. Run `swift sdk list` to obtain the actual IDs. A macOS sysroot alone is insufficient.

From your package directory, run this command with the path to the checked-out action.

```bash
ARM64_SDK=your-arm-id X64_SDK=your-intel-id PRODUCT=Demo bash /path/to/examples/swift-sdk/build.sh
```

The script builds and inspects both executables without running them. Keep host plugins on Linux. Use the iDroid path for Xcode projects or native tests. No SDK download or installation is performed here.
