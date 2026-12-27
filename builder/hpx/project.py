from __future__ import annotations

import shutil
from pathlib import Path
from typing import Sequence

from zeta_forge.build_ops import destdir_path
from zeta_forge.conan_session import ForgeConanProjectBuilder
from zeta_forge.process import CommandError, run_command

HPX_TOOLCHAIN_BLOCKS = (
    "user_toolchain", "generic_system", "compilers", "android_system", "apple_system",
    "fpic", "arch_flags", "linker_scripts", "rpath_link_flags", "libcxx", "vs_runtime",
    "vs_debugger_environment", "parallel", "extra_flags", "cmake_flags_init",
    "extra_variables", "try_compile", "find_paths", "pkg_config", "rpath", "shared",
    "output_dirs", "variables", "preprocessor",
)


class HpxBuilder(ForgeConanProjectBuilder):
    native_conan_target = "hpx"
    enabled_toolchain_blocks = HPX_TOOLCHAIN_BLOCKS

    @property
    def project_name(self) -> str:
        return "HPX"

    @property
    def source_dir(self) -> Path:
        return self.repo_config.source_dir("ZETA_HPX_SRC_DIR")

    @property
    def missing_source_hint(self) -> str:
        return "Set ZETA_HPX_SRC_DIR to a local checkout or initialize the submodule with: git submodule update --init --recursive 3rd/hpx"

    @property
    def source_git_commit(self) -> str:
        """Read HEAD exactly; HPX's path-filtered log can skip merge commits."""
        try:
            result = run_command(
                ["git", "-C", str(self.source_dir), "rev-parse", "HEAD"],
                check=True,
                capture_output=True,
                log_command=False,
                env=self.repo_config.env,
            )
        except (OSError, CommandError) as exc:
            raise RuntimeError(
                f"Unable to read the HPX source commit from {self.source_dir}"
            ) from exc
        return result.stdout.strip()

    def configure_dependencies(self) -> list[Path]:
        compat_dir = self.script_dir / "cmake" / "conan_compat" / "packages"
        return [*super().configure_dependencies(), *sorted(compat_dir.glob("*.cmake"))]

    def install(
        self, components: Sequence[str] = (), *, prefix: Path | None = None, destdir: Path | None = None,
    ) -> None:
        super().install(components, prefix=prefix, destdir=destdir)
        if destdir is None:
            return

        package = destdir_path(destdir, prefix or self.install_prefix) / "lib/cmake/HPX"
        private = package / "forge-deps"
        private.mkdir()
        compat = self.script_dir / "cmake/conan_compat/packages"
        shutil.copy2(self.conan_generators_dir / "cmakedeps_macros.cmake", private)
        (private / "ForgeHPXConanPath.cmake").write_text(
            'set(_hpx_conan_generators_dir "${CMAKE_CURRENT_LIST_DIR}")\n', encoding="utf-8",
        )
        for name, module, find in (
            ("Asio", "HPX_SetupAsio.cmake", "find_package(Asio 1.12.0)"),
            ("Hwloc", "HPX_FindHwloc.cmake", "find_package(Hwloc)"),
            ("Jemalloc", "HPX_SetupAllocator.cmake", "find_package(Jemalloc)"),
        ):
            lower = name.lower()
            shutil.copy2(compat / f"{name}Config.cmake", private)
            for pattern in (f"{lower}-*.cmake", f"{lower}Targets.cmake"):
                for source in sorted(self.conan_generators_dir.glob(pattern)):
                    shutil.copy2(source, private)
            if not (private / f"{lower}-config.cmake").is_file():
                raise RuntimeError(f"HPX Conan package configuration is missing for {name}")

            script = package / module
            contents = script.read_text(encoding="utf-8")
            if contents.count(find) != 1:
                raise RuntimeError(f"HPX dependency lookup changed in {module}: {find}")
            lookup = f'include("${{CMAKE_CURRENT_LIST_DIR}}/forge-deps/{name}Config.cmake")'
            script.write_text(contents.replace(find, lookup), encoding="utf-8")

    def configure_command(self) -> list[object]:
        source_commit = self.source_git_commit
        return [
            *self.configure_arguments(suppress_dev_warnings=False),
            f"-DCMAKE_TOOLCHAIN_FILE={self.conan_toolchain_file}",
            "-DHPX_WITH_MALLOC=jemalloc",
            "-DHPX_WITH_NETWORKING=ON",
            "-DHPX_WITH_PARCELPORT_MPI=ON",
            f"-DCMAKE_INSTALL_PREFIX={self.install_prefix}",
            "-DHPX_WITH_FETCH_ASIO=OFF",
            "-DHPX_WITH_FETCH_BOOST=OFF",
            "-DHPX_WITH_FETCH_HWLOC=OFF",
            "-DHPX_WITH_FETCH_STDEXEC=ON",
            "-DHPX_WITH_STDEXEC_TAG=1d58877ad898fa3422658d47b28f67deb9c10e80",
            f"-DHPX_WITH_GIT_COMMIT={source_commit}",
            f"-DHPX_WITH_GIT_COMMIT_SHORT={source_commit[:7]}",
            "-DHPX_WITH_PKGCONFIG=OFF",
            "-DBUILD_SHARED_LIBS=OFF",
            "-DHPX_WITH_STATIC_LINKING=ON",
            "-DHPX_WITH_TESTS=OFF",
            "-DHPX_WITH_EXAMPLES=OFF",
            "-DHPX_WITH_TOOLS=ON",
            f"-DHPX_WITH_CXX_STANDARD={self.repo_config.cxx_standard}",
        ]
