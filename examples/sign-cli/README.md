From this checkout with rcodesign on PATH, supply a Developer ID Application
P12 file and inject P12_PASSWORD from a secret in a trusted release job.

    python3 -m cross_macos.sign_cli dist/tool dist/tool-signed --p12-file "$CERT"

Optionally add `--entitlements rights.plist`. The helper requests hardened
runtime and timestamping, checks signature presence on the staged executable
and refuses to overwrite an existing output. Keep the original executable bit.
This structural check does not validate certificate trust. Remove the caller's
certificate file after use. No packaging or notarization is performed.
