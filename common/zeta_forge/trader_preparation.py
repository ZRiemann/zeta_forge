"""Prepare the dependencies of Trader's default Release build on Debian."""

from __future__ import annotations

import shutil
import sys
import tempfile
import time
from collections.abc import Callable

from .build_log import log
from .debian_prep import DebianPreparer
from .host_toolchains import ensure_rust_toolchain
from .process import run_command


def prepare_trader(preparer: DebianPreparer, *, prepare_native: Callable[[], None]) -> None:
    config = preparer.repo_config
    zpp = config.zetax_root / "zpp"
    vault = config.zetax_root / "zeta_vault"
    trader = config.zetax_root / "zeta_trader"
    for checkout in (zpp, vault, trader):
        if not (checkout / "zbuild.py").is_file():
            raise RuntimeError(f"Missing {checkout.name} checkout at {checkout}")
    if not (trader / "zeta-rust.toml").is_file():
        raise RuntimeError(f"Missing Trader Rust workspace declaration at {trader / 'zeta-rust.toml'}")

    started = time.monotonic()
    packages = ("libclang-dev", "libwebkit2gtk-4.1-dev", "libsoup-3.0-dev", "libssl-dev", "libxdo-dev")
    if not (shutil.which("node") and shutil.which("npm")):
        packages += ("nodejs", "npm")
    preparer.run(extra_packages=packages)
    ensure_rust_toolchain(config.forge_root, trader)

    prepare_native()
    steps = (
        (zpp, "install", "zpp", "zpp_nng", "zpp_hpx"),
        (vault, "install", "zeta_vault_cpp"),
        (trader, "fetch", "zeta_owl"),
        (trader, "doctor"),
    )
    for checkout, action, *targets in steps:
        run_command(
            [sys.executable, checkout / "zbuild.py", action, *targets, "--profile", "release"],
            cwd=checkout,
            env=config.env,
        )
    prefix = config.install_prefix
    deps = prefix / "lib/cmake/zeta_deps/Release"
    with tempfile.TemporaryDirectory(prefix="zeta-trader-configure-") as directory:
        run_command(
            ["cmake", "-S", trader, "-B", directory, "-G", "Ninja",
             "-DCMAKE_BUILD_TYPE=Release", "-DZETA_TRADER_BUILD_TESTS=OFF",
             f"-DCMAKE_PREFIX_PATH={deps};{prefix}", f"-DCMAKE_INSTALL_PREFIX={prefix}"],
            cwd=trader, env=config.env,
        )
    elapsed = time.monotonic() - started
    log("I", f"zeta_trader Release development environment is ready at {config.install_prefix}")
    print(f"ZETA_PREPARE_DONE status=0 project=zeta_trader profile=release elapsed_seconds={elapsed:.3f}")
