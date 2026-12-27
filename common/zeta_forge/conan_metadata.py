"""Read scalar values emitted by Conan CMakeDeps."""

import re
from pathlib import Path


def cmake_value(path: Path, name: str) -> str:
    if not path.is_file():
        raise RuntimeError(f"Conan CMake metadata is missing: {path}")
    match = re.search(
        rf'^set\({re.escape(name)} "([^"]+)"\)$',
        path.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    if match is None:
        raise RuntimeError(f"Conan CMake metadata has no {name}: {path}")
    return match.group(1)
