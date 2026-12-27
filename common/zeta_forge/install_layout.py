"""Paths shared by native publication and workspace consumers."""

from dataclasses import dataclass
from pathlib import Path

DEPS_PATH = Path("lib/cmake/zeta_deps")


@dataclass(frozen=True)
class InstallLayout:
    root: Path
    build_type: str

    def __post_init__(self) -> None:
        if not self.root.is_absolute() or self.build_type not in ("Release", "Debug"):
            raise ValueError(f"Invalid ZETA_INSTALL_ROOT or profile: {self.root} ({self.build_type})")

    @property
    def prefix(self) -> Path:
        return self.root / self.build_type

    @property
    def deps(self) -> Path:
        return self.prefix / DEPS_PATH

    def cmake_arguments(self) -> list[str]:
        return [
            f"-DCMAKE_BUILD_TYPE={self.build_type}",
            f"-DCMAKE_PREFIX_PATH={self.deps};{self.prefix}",
            f"-DCMAKE_INSTALL_PREFIX={self.prefix}",
        ]

    def validate(self) -> None:
        for name in ("Release", "Debug"):
            directory = self.root / name
            if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
                raise ValueError(f"Unsafe native installation directory: {directory}")
