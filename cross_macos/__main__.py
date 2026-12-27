"""CLI entrypoint for clean-room macOS cross-compilation, signing, packaging, and verification."""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

from .apple_clt import fetch_or_locate_sdk
from .common import CrossMacOSError, get_input, log, parse_bool, register_cleanup_path, set_output
from .package import PackageRequest, run_package
from .signing import NotaryConfig, SigningConfig, notarize_artifact, sign_bundle, sign_macho_binary
from .tools import DEFAULT_RCODESIGN_VERSION, provision_release_tools, provision_toolchain
from .verify import verify_bundle, verify_dmg, verify_macho_binary, verify_pkg, verify_xcframework
from .wrappers import (
    generate_release_tool_wrappers,
    generate_toolchain_wrappers,
    run_codesign_shim,
    run_ld64_wrapper,
)


def _sdk_cache_scope(root: Path, url: str, version: str) -> Path:
    # Keep credentials and user-supplied paths out of cache directory names.
    source = "url:" + url if url else "clt:" + version.strip().lower()
    return root / hashlib.sha256(source.encode()).hexdigest()


def _default_cache_dir() -> Path:
    runner_temp = os.environ.get("RUNNER_TEMP")
    if runner_temp:
        return Path(runner_temp) / "macos-cross-sdk"
    return Path.home() / ".cache" / "macos-cross" / "sdk"


def _default_work_dir() -> Path:
    runner_temp = os.environ.get("RUNNER_TEMP")
    if runner_temp:
        return Path(runner_temp) / "macos-cross-tools"
    return Path.home() / ".cache" / "macos-cross" / "tools"


def _cmd_setup(args: argparse.Namespace) -> int:
    skip_sdk = (
        args.skip_sdk
        if args.skip_sdk is not None
        else parse_bool(get_input("skip-sdk"), False)
    )
    install_rcodesign = (
        args.install_rcodesign
        if args.install_rcodesign is not None
        else parse_bool(get_input("install-rcodesign", "true"), True)
    )
    accept = args.accept_apple_sdk_license or parse_bool(get_input("accept-apple-sdk-license"), False)
    sdk_cache = Path(args.sdk_cache_dir or get_input("sdk-cache-dir") or str(_default_cache_dir())).expanduser().resolve()
    work_dir = Path(args.work_dir or get_input("work-dir") or str(_default_work_dir())).expanduser().resolve()
    local_sdk = args.local_sdk_path or get_input("local-sdk-path")
    sdk_url = args.sdk_archive_url or get_input("sdk-archive-url")
    sdk_version = args.sdk_version or get_input("sdk-version", "latest-universal")
    sdk_cache = _sdk_cache_scope(sdk_cache, sdk_url, sdk_version)
    dep_target = args.deployment_target or get_input("deployment-target", "13.0")
    rcodesign_ver = args.rcodesign_version or get_input("rcodesign-version", DEFAULT_RCODESIGN_VERSION)
    codesign_shim = (
        args.install_codesign_shim
        if args.install_codesign_shim is not None
        else parse_bool(get_input("install-codesign-shim", "true"), True)
    )
    scrub_sdk = (
        args.scrub_sdk_on_post
        if args.scrub_sdk_on_post is not None
        else parse_bool(get_input("scrub-sdk-on-post", "true"), True)
    )
    repo_root = Path(__file__).resolve().parent.parent

    if skip_sdk:
        if local_sdk or sdk_url:
            raise CrossMacOSError("skip-sdk cannot be combined with local-sdk-path or sdk-archive-url")
        release_bins = provision_release_tools(
            work_dir,
            auto_install=True,
            install_rcodesign=install_rcodesign,
            rcodesign_version=rcodesign_ver,
        )
        generate_release_tool_wrappers(
            work_dir=work_dir,
            repo_root=repo_root,
            bins=release_bins,
            install_codesign_shim=codesign_shim and install_rcodesign,
        )
        return 0

    bins = provision_toolchain(work_dir, auto_install=True, rcodesign_version=rcodesign_ver)
    sdk = fetch_or_locate_sdk(
        cache_dir=sdk_cache,
        accept_apple_sdk_license=accept,
        local_sdk_path=local_sdk,
        sdk_archive_url=sdk_url,
        sdk_archive_sha256=args.sdk_archive_sha256 or get_input("sdk-archive-sha256"),
        sdk_version=sdk_version,
    )

    # Register ephemeral SDK directory for unconditional teardown scrubbing in post.mjs
    if scrub_sdk and not local_sdk and not sdk.from_cache:
        register_cleanup_path(sdk.staging_dir or sdk_cache)

    generate_toolchain_wrappers(
        work_dir=work_dir,
        repo_root=repo_root,
        sdk=sdk,
        bins=bins,
        deployment_target=dep_target,
        install_codesign_shim=codesign_shim,
    )
    return 0


def _cmd_package(args: argparse.Namespace) -> int:
    def pick(cli_val: str | None, input_name: str, default: str = "") -> str:
        if cli_val is not None and cli_val != "":
            return cli_val
        return get_input(input_name, default)

    def pick_bool(cli_val: bool | None, input_name: str, default: bool) -> bool:
        if cli_val is not None:
            return cli_val
        return parse_bool(get_input(input_name), default)

    app_name = pick(args.app_name, "app-name")
    bundle_id = pick(args.bundle_id, "bundle-id")
    bundle_type = pick(args.bundle_type, "bundle-type", "app").lower()
    build_pkg = pick_bool(args.build_pkg, "build-pkg", False)
    if not app_name:
        raise CrossMacOSError("app-name is required")
    if bundle_type != "binary" and not bundle_id:
        raise CrossMacOSError("Both app-name and bundle-id are required")
    if bundle_type == "binary" and build_pkg and not bundle_id:
        raise CrossMacOSError("bundle-id is required when build-pkg is enabled")

    rcodesign_bin = os.environ.get("MACOS_CROSS_RCODESIGN", "rcodesign")
    signing = SigningConfig(
        identity=pick(args.codesign_identity, "codesign-identity", "adhoc"),
        p12_file=pick(args.p12_file, "p12-file"),
        p12_base64=pick(args.p12_base64, "p12-base64"),
        p12_password=pick(args.p12_password, "p12-password"),
        entitlements_path=pick(args.entitlements, "entitlements"),
        hardened_runtime=pick_bool(args.hardened_runtime, "hardened-runtime", False),
        timestamp=pick_bool(args.timestamp, "timestamp", True),
        rcodesign_bin=rcodesign_bin,
    )

    inst_p12 = pick(args.installer_p12_base64, "installer-p12-base64")
    inst_signing: SigningConfig | None = None
    inst_file = pick(args.installer_p12_file, "installer-p12-file")
    if inst_p12 or inst_file:
        inst_signing = SigningConfig(
            identity=pick(args.installer_identity, "installer-identity", "Developer ID Installer"),
            p12_file=inst_file,
            p12_base64=inst_p12,
            p12_password=pick(args.installer_p12_password, "installer-p12-password"),
            rcodesign_bin=rcodesign_bin,
        )

    notary = NotaryConfig(
        key_id=pick(args.asc_key_id, "app-store-connect-key-id"),
        issuer_id=pick(args.asc_issuer_id, "app-store-connect-issuer-id"),
        private_key=pick(args.asc_private_key, "app-store-connect-private-key"),
        api_key_path=pick(args.asc_api_key_file, "app-store-connect-api-key-file"),
        rcodesign_bin=rcodesign_bin,
    )

    slices_raw = pick(args.xcframework_slices, "xcframework-slices")
    slices = [line.strip() for line in slices_raw.splitlines() if line.strip()]

    default_build_dmg = bundle_type != "binary"
    req = PackageRequest(
        app_name=app_name,
        bundle_id=bundle_id,
        version=pick(args.version, "version", "1.0.0"),
        build_number=pick(args.build_number, "build-number"),
        min_macos_version=pick(args.min_macos_version, "min-macos-version", "13.0"),
        bundle_type=bundle_type,
        bundle_extension=pick(args.bundle_extension, "bundle-extension"),
        arm64_binary=pick(args.arm64_binary, "arm64-binary"),
        x64_binary=pick(args.x64_binary, "x64-binary"),
        universal=pick_bool(args.universal, "universal", False),
        app_bundle=pick(args.app_bundle, "app-bundle"),
        resources_dir=pick(args.resources_dir, "resources-dir"),
        frameworks_dir=pick(args.frameworks_dir, "frameworks-dir"),
        icon_path=pick(args.icon_path, "icon-path"),
        info_plist_extra=pick(args.info_plist_extra, "info-plist-extra"),
        out_dir=pick(args.out_dir, "out-dir", "dist-macos"),
        strip_symbols=pick_bool(args.strip_symbols, "strip-symbols", True),
        extract_dsym=pick_bool(args.extract_dsym, "extract-dsym", False),
        archive_format=pick(args.archive_format, "archive-format"),
        build_dmg=pick_bool(args.build_dmg, "build-dmg", default_build_dmg),
        dmg_out=pick(args.dmg_out, "dmg-out"),
        build_pkg=build_pkg,
        pkg_install_location=pick(args.pkg_install_location, "pkg-install-location"),
        pkg_scripts_dir=pick(args.pkg_scripts_dir, "pkg-scripts-dir"),
        build_xcframework=pick_bool(args.build_xcframework, "build-xcframework", False),
        xcframework_name=pick(args.xcframework_name, "xcframework-name"),
        xcframework_slices=slices,
        signing=signing,
        installer_signing=inst_signing,
        notarize=pick_bool(args.notarize, "notarize", False),
        notary=notary,
        verify=pick_bool(args.verify, "verify", True),
    )
    run_package(req)
    return 0


def _cmd_sign(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser().resolve()
    p12_password = args.p12_password or os.environ.get("MACOS_P12_PASSWORD", "") or os.environ.get("P12_PASSWORD", "")
    identity = args.codesign_identity or ("developer-id" if (args.p12_file or args.p12_base64) else "adhoc")
    cfg = SigningConfig(
        identity=identity,
        p12_file=args.p12_file,
        p12_base64=args.p12_base64,
        p12_password=p12_password,
        entitlements_path=args.entitlements,
        hardened_runtime=bool(args.hardened_runtime),
        timestamp=bool(args.timestamp),
        rcodesign_bin=os.environ.get("MACOS_CROSS_RCODESIGN", "rcodesign"),
    )
    if target.is_dir():
        if args.output:
            raise CrossMacOSError("--output is only supported when signing a standalone Mach-O file")
        sign_bundle(target, cfg)
        if args.verify:
            verify_bundle(target, require_signed=identity.lower() not in ("none", "skip", "unsigned"))
        return 0
    out_path = Path(args.output).expanduser().resolve() if args.output else None
    signed = sign_macho_binary(
        target,
        cfg,
        output_path=out_path,
        overwrite=args.overwrite,
        verify=args.verify,
    )
    set_output("signed-path", str(signed))
    return 0


def _cmd_notarize(args: argparse.Namespace) -> int:
    target = Path(args.path).expanduser().resolve()
    cfg = NotaryConfig(
        key_id=args.asc_key_id or os.environ.get("ASC_KEY_ID", ""),
        issuer_id=args.asc_issuer_id or os.environ.get("ASC_ISSUER_ID", ""),
        private_key=args.asc_private_key or os.environ.get("ASC_PRIVATE_KEY_P8", ""),
        api_key_path=args.asc_api_key_file,
        rcodesign_bin=os.environ.get("MACOS_CROSS_RCODESIGN", "rcodesign"),
    )
    submission_id = notarize_artifact(target, cfg, staple=args.staple, timeout=args.timeout)
    if submission_id:
        set_output("submission-id", submission_id)
        print(submission_id, flush=True)
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    target = Path(args.path).resolve()
    if args.expect_entitlements and (not target.is_file() or target.suffix.lower() in (".pkg", ".dmg", ".xcframework")):
        raise CrossMacOSError("--expect-entitlements requires a Mach-O file")
    if args.expect_entitlements:
        args.require_signed = True
    arches = {a.strip() for a in args.arches.split(",") if a.strip()} if args.arches else None
    suffix = target.suffix.lower()
    if args.nested_arches and (not arches or not target.is_dir() or suffix == ".xcframework"):
        raise CrossMacOSError("--nested-arches requires a bundle and --arches")
    if suffix == ".dmg":
        verify_dmg(target)
    elif suffix == ".pkg":
        verify_pkg(target)
    elif suffix == ".xcframework":
        verify_xcframework(target)
    elif target.is_file():
        errors = verify_macho_binary(target, expected_arches=arches, require_signed=args.require_signed)
        if errors:
            raise CrossMacOSError("Mach-O verification failed:\n  - " + "\n  - ".join(errors))
        if args.expect_entitlements:
            from .entitlements import check_entitlements
            check_entitlements(target, args.expect_entitlements)
        log(f"Verified Mach-O {target.name}")
    else:
        verify_bundle(target, expected_arches=arches, require_signed=args.require_signed,
                      check_nested_arches=args.nested_arches)
    return 0


def main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    # Fast-path passthrough subcommands that receive arbitrary foreign flags
    if args_list and args_list[0] == "ld64-wrap":
        return run_ld64_wrapper(args_list[1:])
    if args_list and args_list[0] == "codesign-shim":
        return run_codesign_shim(args_list[1:])

    parser = argparse.ArgumentParser(prog="cross_macos", description="Clean-room macOS cross-compile & package toolkit")
    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", help="Provision LLVM, rcodesign, Apple CLT SDK, and cross-compile wrappers")
    p_setup.add_argument("--skip-sdk", action=argparse.BooleanOptionalAction, default=None)
    p_setup.add_argument("--install-rcodesign", action=argparse.BooleanOptionalAction, default=None)
    p_setup.add_argument("--accept-apple-sdk-license", action="store_true", default=False)
    p_setup.add_argument("--sdk-cache-dir", default="")
    p_setup.add_argument("--work-dir", default="")
    p_setup.add_argument("--local-sdk-path", default="")
    p_setup.add_argument("--sdk-archive-url", default="")
    p_setup.add_argument("--sdk-archive-sha256", default="")
    p_setup.add_argument("--sdk-version", default="")
    p_setup.add_argument("--deployment-target", default="")
    p_setup.add_argument("--rcodesign-version", default="")
    p_setup.add_argument("--install-codesign-shim", action=argparse.BooleanOptionalAction, default=None)
    p_setup.add_argument("--scrub-sdk-on-post", action=argparse.BooleanOptionalAction, default=None)

    p_pkg = sub.add_parser("package", help="Assemble, sign, package (.dmg/.pkg/.xcframework), notarize, and verify")
    p_pkg.add_argument("--app-name", default="")
    p_pkg.add_argument("--bundle-id", default="")
    p_pkg.add_argument("--version", default="")
    p_pkg.add_argument("--build-number", default="")
    p_pkg.add_argument("--min-macos-version", default="")
    p_pkg.add_argument("--bundle-type", default="")
    p_pkg.add_argument("--bundle-extension", default="")
    p_pkg.add_argument("--arm64-binary", default="")
    p_pkg.add_argument("--x64-binary", default="")
    p_pkg.add_argument("--universal", action=argparse.BooleanOptionalAction, default=None)
    p_pkg.add_argument("--app-bundle", default="")
    p_pkg.add_argument("--resources-dir", default="")
    p_pkg.add_argument("--frameworks-dir", default="")
    p_pkg.add_argument("--icon-path", default="")
    p_pkg.add_argument("--info-plist-extra", default="")
    p_pkg.add_argument("--out-dir", default="")
    p_pkg.add_argument("--strip-symbols", action=argparse.BooleanOptionalAction, default=None)
    p_pkg.add_argument("--extract-dsym", action=argparse.BooleanOptionalAction, default=None)
    p_pkg.add_argument("--archive-format", choices=["zip", "tar.gz"], default="")
    p_pkg.add_argument("--build-dmg", action=argparse.BooleanOptionalAction, default=None)
    p_pkg.add_argument("--dmg-out", default="")
    p_pkg.add_argument("--build-pkg", action=argparse.BooleanOptionalAction, default=None)
    p_pkg.add_argument("--pkg-install-location", default="")
    p_pkg.add_argument("--pkg-scripts-dir", default="")
    p_pkg.add_argument("--build-xcframework", action=argparse.BooleanOptionalAction, default=None)
    p_pkg.add_argument("--xcframework-name", default="")
    p_pkg.add_argument("--xcframework-slices", default="")
    p_pkg.add_argument("--codesign-identity", default="")
    p_pkg.add_argument("--p12-base64", default="")
    p_pkg.add_argument("--p12-file", default="")
    p_pkg.add_argument("--p12-password", default="")
    p_pkg.add_argument("--entitlements", default="")
    p_pkg.add_argument("--hardened-runtime", action=argparse.BooleanOptionalAction, default=None)
    p_pkg.add_argument("--timestamp", action=argparse.BooleanOptionalAction, default=None)
    p_pkg.add_argument("--installer-identity", default="")
    p_pkg.add_argument("--installer-p12-base64", default="")
    p_pkg.add_argument("--installer-p12-file", default="")
    p_pkg.add_argument("--installer-p12-password", default="")
    p_pkg.add_argument("--notarize", action=argparse.BooleanOptionalAction, default=None)
    p_pkg.add_argument("--asc-key-id", default="")
    p_pkg.add_argument("--asc-issuer-id", default="")
    p_pkg.add_argument("--asc-private-key", default="")
    p_pkg.add_argument("--asc-api-key-file", default="")
    p_pkg.add_argument("--verify", action=argparse.BooleanOptionalAction, default=None)

    p_sign = sub.add_parser("sign", help="Sign a standalone Mach-O binary or macOS bundle with rcodesign")
    p_sign.add_argument("path")
    p_sign.add_argument("--output", default="", help="Stage and sign a copy at this path without modifying source")
    p_sign.add_argument("--overwrite", action="store_true", default=False)
    p_sign.add_argument("--codesign-identity", default="")
    p_sign.add_argument("--p12-file", default="")
    p_sign.add_argument("--p12-base64", default="")
    p_sign.add_argument("--p12-password", default="")
    p_sign.add_argument("--entitlements", default="")
    p_sign.add_argument("--hardened-runtime", action=argparse.BooleanOptionalAction, default=False)
    p_sign.add_argument("--timestamp", action=argparse.BooleanOptionalAction, default=True)
    p_sign.add_argument("--verify", action=argparse.BooleanOptionalAction, default=True)

    p_notary = sub.add_parser("notarize", help="Submit a .dmg, .pkg, or .zip artifact to Apple Notary API")
    p_notary.add_argument("path")
    p_notary.add_argument("--staple", action=argparse.BooleanOptionalAction, default=None)
    p_notary.add_argument("--timeout", type=int, default=1800)
    p_notary.add_argument("--asc-key-id", default="")
    p_notary.add_argument("--asc-issuer-id", default="")
    p_notary.add_argument("--asc-private-key", default="")
    p_notary.add_argument("--asc-api-key-file", default="")

    p_ver = sub.add_parser("verify", help="Verify a standalone Mach-O, macOS .app, plugin, .dmg, .pkg, or .xcframework")
    p_ver.add_argument("--expect-entitlements", metavar="PLIST",
                       help="Require matching top-level XML entitlement values in every Mach-O slice (structural only)")
    p_ver.add_argument("path")
    p_ver.add_argument("--arches", default="")
    p_ver.add_argument("--nested-arches", action="store_true",
                       help="Require --arches on every Mach-O inside a bundle, including helpers")
    p_ver.add_argument("--require-signed", action="store_true", default=False)

    p_ver.add_argument("--check-linkage", action="store_true",
                       help="Check a main executable's direct LC_LOAD_DYLIB paths and relative LC_RPATH entries")
    parsed = parser.parse_args(args_list)
    try:
        if parsed.command == "setup":
            return _cmd_setup(parsed)
        if parsed.command == "package":
            return _cmd_package(parsed)
        if parsed.command == "sign":
            return _cmd_sign(parsed)
        if parsed.command == "notarize":
            return _cmd_notarize(parsed)
        if parsed.command == "verify":
            result = _cmd_verify(parsed)
            if parsed.check_linkage:
                from .linkage import audit_linkage
                audit_linkage(Path(parsed.path).resolve())
            return result
    except CrossMacOSError as exc:
        print(f"[macos-cross] ERROR: {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
