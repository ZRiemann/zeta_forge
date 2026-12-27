#!/usr/bin/env python3
from __future__ import annotations

import argparse
import sys
from functools import partial
from pathlib import Path

FORGE_ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(FORGE_ROOT / "common"), str(FORGE_ROOT)]

from zeta_forge.android_setup import prepare_android
from zeta_forge.build_contract import Request
from zeta_forge.config import load_repo_config
from zeta_forge.debian_prep import DebianPreparer
from zeta_forge.host_toolchains import ensure_rust_toolchain, ensure_zig_toolchain
from zeta_forge.process import cpu_count
from zeta_forge.trader_preparation import prepare_trader

from builder.native_engine import NativeEngine
from builder.project import NATIVE_TARGETS


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Prepare the Forge host environment or a ZetaX project's development environment.",
        epilog="Prepare or update a Trader workspace with %(prog)s --project zeta_trader.",
    )
    parser.add_argument(
        "--python-version",
        default=None,
        help="Optional Python version passed to uv for Conan tooling. By default, follow the active ZetaX/uv environment.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--project", choices=("zeta_trader",),
        help="Prepare the selected development environment for the named sibling checkout.",
    )
    mode.add_argument(
        "--toolchain", choices=("rust", "zig", "android"),
        help="Install or repair the selected Forge-approved toolchain.",
    )
    parser.add_argument(
        "--rust-project", type=Path,
        help="Rust project providing the toolchain and capability declarations.",
    )
    parser.add_argument(
        "--android-project", type=Path,
        help="Android Gradle project directory containing the Forge toolchain requirements.",
    )
    parser.add_argument(
        "--with-android-studio", action="store_true", help="Also install Android Studio and its launchers.",
    )
    parser.add_argument(
        "--accept-android-licenses", action="store_true", help="Confirm that you have reviewed and accept the Android terms.",
    )
    parser.add_argument("--profile", choices=("release", "debug"),
                        help="Native project profile (default release). Requires --project.")
    args = parser.parse_args()
    if args.profile and not args.project:
        parser.error("--profile requires --project")
    if (args.toolchain == "rust") != (args.rust_project is not None):
        parser.error("--toolchain rust and --rust-project must be specified together")
    if (args.toolchain == "android") != (args.android_project is not None):
        parser.error("--toolchain android and --android-project must be specified together")
    if args.toolchain != "android" and (args.with_android_studio or args.accept_android_licenses):
        parser.error("Android installation options require --toolchain android")
    if args.toolchain and args.python_version is not None:
        parser.error("--python-version applies to Conan host preparation")
    return args


def main() -> int:
    args = parse_args()
    if args.toolchain == "rust":
        ensure_rust_toolchain(FORGE_ROOT, args.rust_project.resolve())
        return 0
    if args.toolchain == "zig":
        ensure_zig_toolchain()
        return 0
    if args.toolchain == "android":
        prepare_android(
            args.android_project.resolve(),
            with_studio=args.with_android_studio,
            accept_licenses=args.accept_android_licenses,
        )
        return 0
    repo_config = load_repo_config(Path(__file__))
    preparer = DebianPreparer(
        script_path=Path(__file__),
        repo_config=repo_config,
        python_version=args.python_version,
    )
    if args.project == "zeta_trader":
        native = NativeEngine(repo_config.forge_root / "zbuild.py", NATIVE_TARGETS, config=repo_config)
        request = Request("build", args.profile or "release", cpu_count(), None)
        prepare_trader(preparer, request, prepare_native=partial(native.prepare_install, request, ("deps", "hpx", "nng")))
    else:
        preparer.run()
        preparer.print_summary()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(exc, file=sys.stderr)
        raise SystemExit(1)
