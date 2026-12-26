#!/usr/bin/env python3
"""Patch tiann/iDroid tools/fwprep/install.go for headless macOS CI builds.

When IDROID_HEADLESS_MACOS=1 is set:
1. Skips macOS desktop GUI/AI/media directories during APFS extraction (~10-12 GB saved).
2. Deletes each large .dmg.aea immediately after its volume finishes extracting (unless -keep),
   keeping peak disk usage low enough for standard GitHub Actions ubuntu-24.04-arm runners.
"""

import pathlib
import sys

if len(sys.argv) != 2:
    sys.exit("usage: fwprep-headless-macos.py <path/to/tools/fwprep/install.go>")

path = pathlib.Path(sys.argv[1])
src = path.read_text()

if "IDROID_HEADLESS_MACOS" in src:
    print("install.go already patched for headless macOS")
    sys.exit(0)

# 1. Inject directory skip filter into installEntries()
target_filter = '''\tif system && dir == "" {
\t\t\t// The APFS driver's placeholder does not belong in the root.
\t\t\treturn slices.DeleteFunc(entries, func(e apfs.Entry) bool { return e.Name == ".file" })
\t\t}'''

replacement_filter = '''\tif system && dir == "" {
\t\t\t// The APFS driver's placeholder does not belong in the root.
\t\t\treturn slices.DeleteFunc(entries, func(e apfs.Entry) bool { return e.Name == ".file" })
\t\t}
\t\tif system && os.Getenv("IDROID_HEADLESS_MACOS") == "1" {
\t\t\tif dir == "System" {
\t\t\t\tentries = slices.DeleteFunc(entries, func(e apfs.Entry) bool {
\t\t\t\t\tswitch e.Name {
\t\t\t\t\tcase "Applications", "iOSSupport", "x86Support":
\t\t\t\t\t\treturn true
\t\t\t\t\t}
\t\t\t\t\treturn false
\t\t\t\t})
\t\t\t} else if dir == "System/Library" {
\t\t\t\tentries = slices.DeleteFunc(entries, func(e apfs.Entry) bool {
\t\t\t\t\tswitch e.Name {
\t\t\t\t\tcase "LinguisticData", "Fonts", "Extensions", "Desktop Pictures",
\t\t\t\t\t\t"Assistant", "Kernels", "Wallpapers", "OnBoardingBundles", "QuickLook",
\t\t\t\t\t\t"Automator", "DriverExtensions", "Speech", "Screen Savers", "AssetsV2",
\t\t\t\t\t\t"Video", "Audio", "PreferencePanes", "ScreenReader", "UserTemplate",
\t\t\t\t\t\t"Caches", "Media", "Sounds", "SpeechSynthesis", "Input Methods":
\t\t\t\t\t\treturn true
\t\t\t\t\t}
\t\t\t\t\treturn false
\t\t\t\t})
\t\t\t}
\t\t}'''

assert target_filter in src, "failed to locate installEntries target in install.go"
src = src.replace(target_filter, replacement_filter, 1)

# 2. Remove systemImage immediately after System volume extraction completes when !*keep
target_sys_close = '''\tim.Close()
\tif err != nil {
\t\treturn fmt.Errorf("system volume: %w", err)
\t}'''

replacement_sys_close = '''\tim.Close()
\tif err != nil {
\t\treturn fmt.Errorf("system volume: %w", err)
\t}
\tif !*keep && !*local && *socket == "" {
\t\t_ = os.Remove(filepath.Join(*firmware, systemImage))
\t}'''

assert target_sys_close in src, "failed to locate system volume close in install.go"
src = src.replace(target_sys_close, replacement_sys_close, 1)

# 3. Remove cryptexImage immediately after OS cryptex extraction completes when !*keep
target_ctx_close = '''\t\tim.Close()
\t\tif err != nil {
\t\t\treturn fmt.Errorf("OS cryptex: %w", err)
\t\t}'''

replacement_ctx_close = '''\t\tim.Close()
\t\tif err != nil {
\t\t\treturn fmt.Errorf("OS cryptex: %w", err)
\t\t}
\t\tif !*keep && !*local && *socket == "" {
\t\t\t_ = os.Remove(filepath.Join(*firmware, fw.cryptexImage))
\t\t}'''

assert target_ctx_close in src, "failed to locate OS cryptex close in install.go"
src = src.replace(target_ctx_close, replacement_ctx_close, 1)

path.write_text(src)
print(f"Patched {path} successfully")
