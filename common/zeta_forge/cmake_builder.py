from __future__ import annotations

import json
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from .config import RepoConfig
from .install_layout import InstallLayout
from .process import cpu_count, run_command


@dataclass(frozen=True)
class CommonBuildArgs:
    build_type: str
    deps_stage: Path | None = field(default=None, kw_only=True)
    stage_prefix: Path | None = field(default=None, kw_only=True)
    jobs: int | None = field(default=None, kw_only=True)
    refresh_conan_lock: bool = field(default=False, kw_only=True)


def cmake_bool(enabled: bool) -> str:
    return "ON" if enabled else "OFF"


class CMakeProjectBuilder:
    source_watch_patterns: tuple[str, ...] = ("CMakeLists.txt", "*.cmake", "*.cmake.in")
    source_prune_dirs: tuple[str, ...] = ("build",)
    uses_conan: bool = True
    reset_conan_on_move: bool = True

    def __init__(
        self, *, script_path: Path, repo_config: RepoConfig, args: CommonBuildArgs
    ) -> None:
        self.script_path = script_path.resolve()
        self.script_dir = self.script_path.parent
        self.repo_config = repo_config
        self.args = args
        self.build_root = self.script_dir / "build"
        self.build_dir = self.build_root / args.build_type
        self.conan_root = self.build_dir / "conan"
        self.conan_generators_dir = self.conan_root / "build" / args.build_type / "generators"
        self.conan_toolchain_file = self.conan_generators_dir / "conan_toolchain.cmake"
        self.conan_stamp = self.build_dir / ".conan.stamp"
        self.configure_stamp = self.build_dir / ".configure.stamp"

    @property
    def layout(self) -> InstallLayout:
        return self.repo_config.layout(self.args.build_type)

    @property
    def install_prefix(self) -> Path:
        return self.args.stage_prefix or self.layout.prefix

    @property
    def project_name(self) -> str:
        raise NotImplementedError

    @property
    def source_dir(self) -> Path:
        raise NotImplementedError

    @property
    def missing_source_hint(self) -> str:
        raise NotImplementedError

    def validate(self) -> None:
        if not self.source_dir.is_dir():
            raise RuntimeError(
                f"{self.project_name} source directory not found: {self.source_dir}\n{self.missing_source_hint}"
            )

    def conan_input_files(self) -> Sequence[Path]:
        return [self.script_dir / "conanfile.py"]

    def configure_dependencies(self) -> Sequence[Path]:
        if not self.uses_conan:
            return []
        return [self.conan_toolchain_file]

    def conan_install_command(self) -> Sequence[object]:
        raise NotImplementedError

    def run_conan(self) -> None:
        run_command(self.conan_install_command(), cwd=self.script_dir, env=self.repo_config.env)

    def configure_command(self) -> Sequence[object]:
        raise NotImplementedError

    def configure_arguments(self, *, suppress_dev_warnings: bool) -> list[object]:
        """Base argv. Builder options follow in their original order."""
        command: list[object] = ["cmake", "-S", self.source_dir, "-B", self.build_dir, "-G", "Ninja"]
        if suppress_dev_warnings:
            command.append("-Wno-dev")
        command.append(f"-DCMAKE_BUILD_TYPE={self.args.build_type}")
        return command

    def workspace_arguments(self) -> list[object]:
        return [
            "cmake", "-S", self.source_dir, "-B", self.build_dir, "-G", "Ninja", "-Wno-dev",
            *self.layout.cmake_arguments(),
            "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
            f"-DCMAKE_CXX_STANDARD={self.repo_config.cxx_standard}",
            f"-DZETA_CMAKE_UTIL_DIR={self.repo_config.forge_root / 'cmake_util'}",
        ]

    def validate_workspace(self, *packages: str) -> None:
        if not (self.repo_config.forge_root / "cmake_util/common.cmake").is_file():
            raise RuntimeError(f"Missing Forge CMake helpers under {self.repo_config.forge_root}")
        if not (self.layout.deps / "ForgePackages.cmake").is_file():
            raise RuntimeError(
                f"Missing {self.args.build_type} Forge packages at {self.layout.deps}. "
                f"Build and install deps --profile {self.args.build_type.lower()} in zeta_forge"
            )

        for package in packages:
            directory = self.layout.prefix / "lib/cmake" / package
            if not (directory / f"{package}Config.cmake").is_file():
                target = {"HPX": "hpx", "zeta_vault": "zeta_vault_cpp"}.get(package, package)
                raise RuntimeError(
                    f"Missing {package} at {directory}. "
                    f"Build and install {target} --profile {self.args.build_type.lower()} first."
                )

    def static_install_arguments(self) -> tuple[str, ...]:
        return (
            f"-DCMAKE_INSTALL_PREFIX={self.install_prefix}",
            f"-DCMAKE_CXX_STANDARD={self.repo_config.cxx_standard}",
            "-DBUILD_SHARED_LIBS=OFF",
        )

    def detect_moved_build_dir(self) -> bool:
        cache_path = self.build_dir / "CMakeCache.txt"
        if not cache_path.is_file():
            return False
        for line in cache_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("CMAKE_CACHEFILE_DIR:INTERNAL="):
                cached_value = Path(line.split("=", 1)[1]).resolve()
                return cached_value != self.build_dir.resolve()
        return False

    def clear_cmake_state(self) -> None:
        self.configure_stamp.unlink(missing_ok=True)
        cache_path = self.build_dir / "CMakeCache.txt"
        cmake_files = self.build_dir / "CMakeFiles"
        if cache_path.exists():
            cache_path.unlink()
        if cmake_files.exists():
            shutil.rmtree(cmake_files)

    def clear_conan_state(self) -> None:
        if self.conan_root.exists():
            shutil.rmtree(self.conan_root)
        if self.conan_stamp.exists():
            self.conan_stamp.unlink()

    def reset_moved_build_state(self) -> None:
        if self.reset_conan_on_move and self.uses_conan:
            self.clear_conan_state()
        self.clear_cmake_state()

    def should_run_conan(self) -> bool:
        if not self.uses_conan:
            return False
        if not self.conan_stamp.is_file():
            return True
        if not self.conan_toolchain_file.is_file():
            return True
        stamp_mtime = self.conan_stamp.stat().st_mtime_ns
        for path in self.conan_input_files():
            if path.exists() and path.stat().st_mtime_ns > stamp_mtime:
                return True
        return False

    def source_tree_is_newer(self) -> bool:
        if not self.configure_stamp.is_file():
            return True
        stamp_mtime = self.configure_stamp.stat().st_mtime_ns
        prune_dirs = set(self.source_prune_dirs)
        for path in self.source_dir.rglob("*"):
            if not path.is_file():
                continue
            relative_parts = path.relative_to(self.source_dir).parts
            if any(part in prune_dirs for part in relative_parts[:-1]):
                continue
            if not any(path.match(pattern) for pattern in self.source_watch_patterns):
                continue
            if path.stat().st_mtime_ns > stamp_mtime:
                return True
        return False

    def should_configure(self) -> bool:
        if not self.configure_stamp.is_file():
            return True
        stamp_mtime = self.configure_stamp.stat().st_mtime_ns
        for path in self.configure_dependencies():
            if path.exists() and path.stat().st_mtime_ns > stamp_mtime:
                return True
        return self.source_tree_is_newer()

    def ensure_build_directory(self) -> None:
        self.build_dir.mkdir(parents=True, exist_ok=True)

    def refresh_compile_commands_entrypoint(self) -> None:
        source = self.build_dir / "compile_commands.json"
        if not source.is_file():
            return

        entrypoint = self.build_root / "compile_commands.json"
        if entrypoint.is_dir():
            raise RuntimeError(f"compile_commands entrypoint is a directory: {entrypoint}")
        if entrypoint.exists() or entrypoint.is_symlink():
            entrypoint.unlink()

        relative_source = source.relative_to(entrypoint.parent)
        try:
            entrypoint.symlink_to(relative_source)
        except OSError:
            shutil.copy2(source, entrypoint)

    def prepare_dependencies(self) -> None:
        """Delegate through existing hooks for legacy and managed Conan builders."""
        if self.should_run_conan():
            self.run_conan()
            self.conan_stamp.touch()

    def prepare(self) -> None:
        """Configure the native tree, including changes in project options."""
        self.validate()
        moved_build_dir = self.detect_moved_build_dir()
        self.ensure_build_directory()
        if moved_build_dir:
            self.reset_moved_build_state()
        self.prepare_dependencies()
        signature = self.build_dir / ".configure.arguments.json"
        command = [str(arg) for arg in self.configure_command()]
        previous = json.loads(signature.read_text()) if signature.is_file() else None
        prefix = next((arg for arg in command if arg.startswith("-DCMAKE_INSTALL_PREFIX=")), None)
        cache = self.build_dir / "CMakeCache.txt"
        if prefix and cache.is_file():
            cached = cache.read_text(encoding="utf-8", errors="ignore").splitlines()
            expected = prefix.split("=", 1)[1]
            if prefix not in (previous or ()) or any(
                line.startswith(("ZETA_DEPS_CMAKE_DIR:", "ZETA_INSTALL_PREFIX:", "CMAKE_MAP_IMPORTED_CONFIG_"))
                or (line.startswith("CMAKE_BUILD_TYPE:") and line.partition("=")[2] != self.args.build_type)
                or (line.startswith("CMAKE_INSTALL_PREFIX:") and line.partition("=")[2] != expected)
                for line in cached
            ):
                self.clear_cmake_state()
        if self.should_configure() or previous != command:
            self.configure_stamp.unlink(missing_ok=True)
            run_command(command, cwd=self.script_dir, env=self.repo_config.env)
            signature.write_text(json.dumps(command), encoding="utf-8")
            self.configure_stamp.touch()
        self.refresh_compile_commands_entrypoint()

    def build(self, targets: Sequence[str] = (), *, jobs: int | None = None) -> None:
        self.prepare()
        command: list[object] = [
            "cmake",
            "--build",
            self.build_dir,
            "--parallel",
            str(jobs or cpu_count()),
        ]
        if targets:
            command.extend(("--target", *targets))
        run_command(command, env=self.repo_config.env)

    def install(
        self,
        components: Sequence[str] = (),
        *,
        prefix: Path | None = None,
        destdir: Path | None = None,
    ) -> None:
        env = self.repo_config.env.copy()
        if destdir is None:
            env.pop("DESTDIR", None)
        else:
            env["DESTDIR"] = str(destdir)
        for component in components or (None,):
            command: list[object] = ["cmake", "--install", self.build_dir]
            if prefix is not None:
                command.extend(("--prefix", prefix))
            if component is not None:
                command.extend(("--component", component))
            run_command(command, env=env)
