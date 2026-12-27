"""Package the Abseil gitlink selected by the gRPC checkout for all deps consumers."""

from __future__ import annotations

import json
import re
import shutil
import tarfile
from pathlib import Path

from .conan_metadata import cmake_value
from .conan_policy import ABSEIL_REFERENCE, MANAGED_ABSEIL_VERSION
from .config import RepoConfig
from .process import run_command

UPSTREAM_RECIPE = "abseil/20260107.1#883e95a7be2b767999f64669ac642e5d"
RECIPE_PATCH = "abseil/grpc-source.patch"
SUBMODULE = "third_party/abseil-cpp"


def source_revision(config: RepoConfig) -> str:
    grpc = config.source_dir("ZETA_GRPC_SRC_DIR")
    entry = run_command(
        ["git", "ls-tree", "HEAD", SUBMODULE], cwd=grpc, env=config.env, capture_output=True,
    ).stdout.split()
    source = grpc / SUBMODULE
    if len(entry) != 4 or entry[:2] != ["160000", "commit"] or not (source / ".git").exists():
        raise RuntimeError(f"Initialize the gRPC Abseil submodule at {source} before building deps")
    revision = entry[2]
    header = run_command(
        ["git", "show", f"{revision}:absl/base/config.h"], cwd=source, env=config.env,
        capture_output=True, check=False,
    )
    version = re.findall(r"^#define ABSL_LTS_RELEASE_(?:VERSION|PATCH_LEVEL) (\d+)$", header.stdout, re.MULTILINE)
    if header.returncode or ".".join(version) != MANAGED_ABSEIL_VERSION:
        raise RuntimeError(
            f"Expected Abseil {MANAGED_ABSEIL_VERSION} at {source} revision {revision}. "
            "Check the gRPC gitlink and Forge dependency policy."
        )
    return revision


def prepare_abseil_recipe(config: RepoConfig, staging: Path, revision: str) -> str:
    """Reuse the pinned component metadata generator, with no upstream source download."""
    command = ["conan", "cache", "path", UPSTREAM_RECIPE]
    result = run_command(command, env=config.env, capture_output=True, check=False)
    if result.returncode:
        run_command(
            ["conan", "download", UPSTREAM_RECIPE, "--only-recipe", "-r", "conancenter"],
            env=config.env,
        )
        result = run_command(command, env=config.env, capture_output=True)
    staging.mkdir()
    shutil.copyfile(Path(result.stdout.strip()) / "conanfile.py", staging / "conanfile.py")
    run_command(["git", "apply", "--no-index", config.builder_dir / RECIPE_PATCH], cwd=staging, env=config.env)
    archive = staging / "abseil.tar"
    run_command(
        ["git", "archive", "--format=tar", "--prefix=src/", "-o", archive, revision],
        cwd=config.source_dir("ZETA_GRPC_SRC_DIR") / SUBMODULE, env=config.env,
    )
    with tarfile.open(archive) as sources:
        sources.extractall(staging, filter="data")
    exported = run_command(
        ["conan", "export", ".", "--version", MANAGED_ABSEIL_VERSION,
         "--user", "zetax", "--channel", "forge", "--format=json"],
        cwd=staging, env=config.env, capture_output=True, check=False,
    )
    if exported.returncode:
        raise RuntimeError(f"Could not export the Forge Abseil recipe: {exported.stderr.strip()}")
    return json.loads(exported.stdout)["reference"]


def verify_resolution(graph: list[dict], profile: str, reference: str) -> None:
    host = [node for node in graph if node["context"] == "host"]
    abseil = [node for node in host if node["ref"].startswith("abseil/")]
    clients = [node for node in host if node["ref"].startswith("clickhouse-cpp/")]
    if (
        not reference.startswith(f"{ABSEIL_REFERENCE}#")
        or len(abseil) != 1 or abseil[0]["ref"] != reference
        or len(clients) != 1 or ("host", reference) not in clients[0]["requires"]
        or any(node["settings"].get("build_type") != profile for node in (*abseil, *clients))
    ):
        raise RuntimeError(f"ClickHouse and gRPC require one Forge Abseil package for {profile}: {reference}")


def package_folder(generators: Path, profile: str) -> Path:
    data = list(generators.glob(f"absl-{profile.lower()}-*-data.cmake"))
    if len(data) != 1:
        raise RuntimeError(f"Expected one Conan Abseil {profile} data file in {generators}")
    folder = Path(cmake_value(data[0], f"abseil_PACKAGE_FOLDER_{profile.upper()}"))
    required = (
        "include/absl/base/config.h", "lib/libabsl_strings.a", "lib/libabsl_int128.a",
        "lib/pkgconfig/absl_strings.pc", "lib/pkgconfig/absl_int128.pc",
    )
    if not folder.is_absolute() or any(not (folder / name).is_file() for name in required):
        raise RuntimeError(f"Missing Forge Abseil {profile} package files at {folder}")
    return folder


def install_pkgconfig(generators: Path, prefix: Path, profile: str) -> None:
    folder = package_folder(generators, profile)
    destination = prefix / "lib/pkgconfig"
    destination.mkdir(parents=True, exist_ok=True)
    paths = {"prefix": folder, "libdir": folder / "lib", "includedir": folder / "include"}
    for source in sorted((folder / "lib/pkgconfig").glob("absl_*.pc")):
        # Conan can relocate a cached binary after CMake generated the .pc files.
        text = re.sub(
            r"^(prefix|libdir|includedir)=.*$",
            lambda match: f"{match[1]}={paths[match[1]]}",
            source.read_text(encoding="utf-8"), flags=re.MULTILINE,
        )
        (destination / source.name).write_text(text, encoding="utf-8")
