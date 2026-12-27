Run from this checkout in a trusted release job with rcodesign on PATH.
Package an already signed executable and provide a caller-managed unified
JSON key from `rcodesign encode-app-store-connect-api-key` in a private
temporary directory. Delete it in an always-run cleanup step.

    zip -j tool.zip dist/tool
    python3 -m cross_macos.notary_zip tool.zip --api-key-path "$KEY_FILE"

The command waits for Apple, prints the submission UUID on success and
sets the step output `submission-id` when available. It never staples a ZIP.
It expects rcodesign's "created submission ID" diagnostic (0.29.0).
On timeout or missing ID, check submission history before resubmitting.
