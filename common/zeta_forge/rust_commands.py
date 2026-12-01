"""Construct commands for an approved Rust toolchain without installing tools."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from .rust_project import RustProject


def rustup_install_path() -> Path:
    cargo_home = Path(os.environ.get("CARGO_HOME") or Path.home() / ".cargo")
    return cargo_home.expanduser().absolute() / "bin/rustup"


def find_rustup() -> Path | None:
    rustup = shutil.which("rustup")
    if rustup:
        return Path(rustup)
    candidate = rustup_install_path()
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return candidate
    return None


def require_rustup() -> Path:
    rustup = find_rustup()
    if rustup is None:
        raise RuntimeError(f"Required Rust toolchain manager not found on PATH or at {rustup_install_path()}")
    return rustup


def rustup_command(project: RustProject, program: str, *arguments: str) -> list[object]:
    return [require_rustup(), "run", project.toolchain_spec["channel"], program, *arguments]


def with_manifest(
    command: list[object], manifest: Path, arguments: tuple[str, ...],
) -> list[object]:
    manifest_arguments = ("--manifest-path", manifest)
    if "--" in arguments:
        separator = arguments.index("--")
        return [*command, *arguments[:separator], *manifest_arguments, *arguments[separator:]]
    return [*command, *arguments, *manifest_arguments]
