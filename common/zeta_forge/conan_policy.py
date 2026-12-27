"""Dependency versions and options for Forge's native Conan consumers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

MANAGED_ABSEIL_VERSION = "20260526.0"
ABSEIL_REFERENCE = f"abseil/{MANAGED_ABSEIL_VERSION}@zetax/forge"
MANAGED_BOOST_VERSION = "1.91.0"
MANAGED_LIBPQ_VERSION = "17.12"
VERSION_OVERRIDES = {
    "boost": ("ZETA_BOOST_VERSION", MANAGED_BOOST_VERSION),
    "openssl": ("ZETA_OPENSSL_VERSION", "3.6.2"),
    "zlib": ("ZETA_ZLIB_VERSION", "1.4"),
    "jemalloc": ("ZETA_JEMALLOC_VERSION", "5.4.0"),
    "fmt": ("ZETA_FMT_VERSION", "12.1.0"),
    "spdlog": ("ZETA_SPDLOG_VERSION", "1.17.0"),
    "sqlite3": ("ZETA_SQLITE_VERSION", "3.54.1"),
}
PINNED_VERSIONS = {
    "asio": "1.38.2",
    "bzip2": "1.0.8",
    "clickhouse-cpp": "2.6.1",
    "double-conversion": "3.4.0",
    "fast_float": "8.4.0",
    "gflags": "2.3.0",
    "glog": "0.7.1",
    "gtest": "1.18.0",
    "hwloc": "2.15.0",
    "libcurl": "8.23.0",
    "libevent": "2.1.12",
    "libpq": MANAGED_LIBPQ_VERSION,
    "libpqxx": "8.0.2",
    "libsodium": "1.0.22",
    "lz4": "1.11.1",
    "snappy": "1.2.1",
    "xz_utils": "5.8.4",
    "zstd": "1.6.0",
}
FOLLY_SUPPORT = (
    "libevent", "bzip2", "xz_utils", "lz4", "zstd", "snappy", "libsodium",
)
SHARED_TLS_PACKAGES = ("zlib", "openssl")
TARGET_DEPENDENCIES = {
    # Downstream Folly config consumers also need its dependencies in the deps prefix.
    "deps": (
        "fmt", "spdlog", "gtest", "sqlite3", "boost", "gflags", "glog",
        "double-conversion", "fast_float", "libcurl", "libpq", "libpqxx", "abseil", "clickhouse-cpp",
        *FOLLY_SUPPORT, *SHARED_TLS_PACKAGES,
    ),
    "hpx": ("boost", "asio", "hwloc", "jemalloc", *SHARED_TLS_PACKAGES),
    "folly": (
        "boost", "double-conversion", "fast_float", "fmt", "gflags", "glog",
        *FOLLY_SUPPORT, *SHARED_TLS_PACKAGES,
    ),
}
STATIC_PACKAGES = frozenset((
    "abseil", "clickhouse-cpp", "libpq", "libpqxx",
    "asio", "boost", "bzip2", "double-conversion", "fmt", "gflags", "glog", "hwloc",
    "jemalloc", "libcurl", "libevent", "libsodium", "lz4", "snappy", "sqlite3", "xz_utils", "zstd",
    *SHARED_TLS_PACKAGES,
))
PACKAGE_OPTIONS = {
    "boost": {"header_only": False},
    "clickhouse-cpp": {"with_openssl": True},
    "glog": {"with_unwind": False},
    "gtest": {"build_gmock": False, "no_main": False},
    "libcurl": {
        "with_nghttp2": True,
        "with_proxy": True,
        "with_ssl": "openssl",
        "with_threaded_resolver": True,
        "with_zlib": True,
    },
    "libevent": {"with_openssl": False},
    "libpq": {"with_openssl": True, "with_lz4": False},
    "spdlog": {"header_only": True},
}


@dataclass(frozen=True)
class NativeConanPolicy:
    requires: tuple[str, ...]
    default_options: dict[str, bool | str]
    forced: tuple[str, ...] = ()


def package_version(package: str, env: Mapping[str, str]) -> str:
    override = VERSION_OVERRIDES.get(package)
    if override is None:
        return PINNED_VERSIONS[package]
    name, default = override
    return env.get(name, default)


def resolve_policy(
    target: str,
    env: Mapping[str, str],
    boost_reference: str,
    libpq_reference: str = f"libpq/{MANAGED_LIBPQ_VERSION}",
    abseil_reference: str = ABSEIL_REFERENCE,
) -> NativeConanPolicy:
    packages = TARGET_DEPENDENCIES[target]
    references = {"abseil": abseil_reference, "boost": boost_reference, "libpq": libpq_reference}
    requires = tuple(
        references.get(name) or f"{name}/{package_version(name, env)}" for name in packages
    )
    options: dict[str, bool | str] = {
        f"{name}/*:shared": False for name in packages if name in STATIC_PACKAGES
    }
    for name in packages:
        options.update(
            {f"{name}/*:{option}": value for option, value in PACKAGE_OPTIONS.get(name, {}).items()}
        )
    if target == "folly":
        # Preserve Folly's independent Boost configuration.
        options["boost/*:zlib"] = False
    # ClickHouse 2.6.1 predates both the gRPC Abseil LTS and Forge zstd 1.6.
    return NativeConanPolicy(requires, options, ("abseil", "zstd") if target == "deps" else ())
