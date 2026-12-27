"""Validate and resolve Forge's native and patched Rust environment."""

from __future__ import annotations

from pathlib import Path

from .conan_openssl import MANIFEST_NAME, read_openssl_manifest
from .config import RepoConfig
from .native_transaction import file_identity, ownership_index, require_ready_prefix
from .rust_patches import patch_environment, validate_patch_inputs
from .rust_project import RustProject
from .state_io import digest_json


def _published_inputs(
    prefix: Path, owners: dict, target: str, *paths: Path,
) -> str:
    profile = prefix.name.lower()
    owner = owners.get(f"{profile}:{target}")
    for path in paths:
        relative = path.relative_to(prefix).as_posix()
        if (not owner or not path.is_file() or not path.resolve().is_relative_to(prefix)
                or file_identity(path) != owner["files"].get(relative)):
            raise RuntimeError(
                f"Missing or modified Forge {target} input at {path}. "
                f"Run zeta_forge/zbuild.py install {target} --profile {profile}"
            )
    return owner["artifact_id"]


def native_environment(
    project: RustProject, repo_config: RepoConfig, *, build_type: str, pending_source: bool = False,
) -> dict[str, str]:
    environment, _ = resolve_environment(
        project, repo_config, build_type=build_type, pending_source=pending_source,
    )
    return environment


def resolve_environment(
    project: RustProject, repo_config: RepoConfig, *, build_type: str, pending_source: bool = False,
) -> tuple[dict[str, str], str | None]:
    environment = repo_config.env.copy()
    identities = []
    if project.native_dependencies:
        layout = repo_config.layout(build_type)
        prefix = layout.prefix
        require_ready_prefix(prefix)
        owners = ownership_index(prefix)["owners"]
        identities.append(str(prefix))
    for dependency in project.native_dependencies:
        if dependency == "openssl-conan":
            identities.append(_published_inputs(prefix, owners, "deps", layout.deps / MANIFEST_NAME))
            package_dir = read_openssl_manifest(prefix)
            expected = {
                "OPENSSL_DIR": str(package_dir),
                "OPENSSL_LIB_DIR": str(package_dir / "lib"),
                "OPENSSL_INCLUDE_DIR": str(package_dir / "include"),
                "OPENSSL_STATIC": "1",
                "OPENSSL_NO_VENDOR": "1",
            }
            for name, value in expected.items():
                current = environment.get(name)
                if current is not None and current != value:
                    raise RuntimeError(
                        f"{name} conflicts with forge Conan OpenSSL: {current!r} != {value!r}"
                    )
            for name in environment:
                if name == "OPENSSL_LIBS" or (
                    name.endswith(
                        (
                            "_OPENSSL_DIR",
                            "_OPENSSL_LIB_DIR",
                            "_OPENSSL_INCLUDE_DIR",
                            "_OPENSSL_STATIC",
                            "_OPENSSL_NO_VENDOR",
                            "_OPENSSL_LIBS",
                        )
                    )
                    and name not in expected
                ):
                    raise RuntimeError(f"{name} overrides forge Conan OpenSSL; unset it")
            environment.update(expected)
            continue
        if dependency != "nng":
            raise RuntimeError(f"Unsupported native Rust dependency: {dependency}")
        header = prefix / "include/nng/nng.h"
        archive = prefix / "lib/libnng.a"
        # With NNG_DIR, nng-sys searches lib exclusively and gives TARGET_NNG_*
        # priority over the unqualified settings supplied by Forge.
        for name in environment:
            if name in {"NNG_LIB_DIR", "NNG_INCLUDE_DIR"} or name.endswith((
                "_NNG_DIR", "_NNG_STATIC", "_NNG_NO_VENDOR", "_NNG_LIB_DIR", "_NNG_INCLUDE_DIR",
            )):
                raise RuntimeError(f"{name} overrides Forge NNG at {prefix}. Unset it before invoking Cargo")
        identities.append(_published_inputs(prefix, owners, "nng", header, archive))
        for name, value in {"NNG_NO_VENDOR": "1", "NNG_DIR": str(prefix), "NNG_STATIC": "1"}.items():
            if environment.get(name, value) != value:
                raise RuntimeError(f"{name} conflicts with Forge NNG at {prefix}")
            environment[name] = value
    fingerprint = digest_json(identities) if identities else None
    if fingerprint:
        # Cargo must invalidate native build scripts even when an archive is
        # replaced in place and its build script only tracks the directory.
        flag = f"--cfg=zetax_native_{fingerprint}"
        key = "CARGO_ENCODED_RUSTFLAGS" if "CARGO_ENCODED_RUSTFLAGS" in environment else "RUSTFLAGS"
        separator = "\x1f" if key == "CARGO_ENCODED_RUSTFLAGS" else " "
        environment[key] = separator.join(filter(None, (environment.get(key), flag)))
    if pending_source:
        validate_patch_inputs(project, repo_config)
    else:
        environment.update(patch_environment(project, repo_config))
    return environment, fingerprint
