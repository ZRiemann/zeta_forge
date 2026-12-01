"""Export the verified 17.12 source using the pinned ConanCenter 17.x recipe."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from .conan_policy import MANAGED_LIBPQ_VERSION
from .config import RepoConfig
from .process import run_command

UPSTREAM_RECIPE = "libpq/17.11#1de8f7c9a6698921395d6dadc427abcd"
SOURCE_SHA256 = "9cf136a703d8ee2f83465c43be4e9e8e7930c82b0bfba13be7e2537be769ac55"


def prepare_libpq_recipe(config: RepoConfig, staging: Path) -> str:
    """Export libpq with the maintained upstream recipe and checked source metadata."""
    def cache_path(*flags: str) -> Path:
        result = run_command(
            ["conan", "cache", "path", UPSTREAM_RECIPE, *flags],
            env=config.env, capture_output=True, check=False,
        )
        path = Path(result.stdout.strip())
        if result.returncode == 0 and path.is_absolute() and path.is_dir():
            return path
        raise FileNotFoundError(f"Conan cache entry missing for {UPSTREAM_RECIPE}")

    try:
        recipe = cache_path()
        sources = cache_path("--folder=export_source")
    except FileNotFoundError:
        run_command(
            ["conan", "download", UPSTREAM_RECIPE, "--only-recipe", "-r", "conancenter"],
            env=config.env,
        )
        recipe = cache_path()
        sources = cache_path("--folder=export_source")

    staging.mkdir()
    shutil.copyfile(recipe / "conanfile.py", staging / "conanfile.py")
    patch = "17.5-pgflex-preserve-environment-variables.patch"
    (staging / "patches").mkdir()
    shutil.copyfile(sources / "patches" / patch, staging / "patches" / patch)
    version = MANAGED_LIBPQ_VERSION
    # JSON is valid YAML and keeps the export independent of a Python YAML dependency.
    metadata = {
        "sources": {version: {
            "url": f"https://ftp.postgresql.org/pub/source/v{version}/postgresql-{version}.tar.bz2",
            "sha256": SOURCE_SHA256,
        }},
        "patches": {version: [{"patch_file": f"patches/{patch}"}]},
    }
    (staging / "conandata.yml").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    result = run_command(
        ["conan", "export", staging, "--version", version, "--format=json"],
        env=config.env, capture_output=True,
    )
    return json.loads(result.stdout)["reference"]
