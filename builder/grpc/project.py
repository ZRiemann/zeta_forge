from __future__ import annotations

import re
import shutil
from pathlib import Path

from zeta_forge.build_ops import destdir_path
from zeta_forge.cmake_builder import CMakeProjectBuilder
from zeta_forge.install_layout import DEPS_PATH
from zeta_forge.native_artifacts import RECEIPT_NAME

DEPENDENCY_LOADER = Path(__file__).resolve().parents[2] / "cmake_util" / "ForgeConanTls.cmake"


class GrpcBuilder(CMakeProjectBuilder):
    uses_conan = False
    reset_conan_on_move = False
    source_watch_patterns = ("CMakeLists.txt", "*.cmake", "*.cmake.in")
    source_prune_dirs = ("build", "cmake/build")

    @property
    def project_name(self) -> str:
        return "gRPC"

    @property
    def source_dir(self) -> Path:
        return self.repo_config.source_dir("ZETA_GRPC_SRC_DIR")

    @property
    def deps_stage(self) -> Path:
        if self.args.deps_stage is None:
            raise ValueError("gRPC requires the matching Forge deps stage")
        return self.args.deps_stage

    @property
    def deps_config(self) -> Path:
        return self.deps_stage / DEPS_PATH

    @property
    def missing_source_hint(self) -> str:
        return "Set ZETA_GRPC_SRC_DIR to a local checkout or initialize the submodule with: git submodule update --init --recursive 3rd/grpc"

    def validate(self) -> None:
        super().validate()
        required_dirs = [
            "third_party/abseil-cpp",
            "third_party/cares/cares",
            "third_party/grpc-proto",
            "third_party/protobuf",
            "third_party/re2",
        ]
        missing = [path for path in required_dirs if not (self.source_dir / path).is_dir()]
        if missing:
            joined = ", ".join(missing)
            raise RuntimeError(
                f"gRPC nested submodules are missing: {joined}\n"
                "Initialize them with: git submodule update --init --recursive 3rd/grpc"
            )

    def configure_dependencies(self) -> list[Path]:
        return [DEPENDENCY_LOADER, self.deps_stage / RECEIPT_NAME]

    def configure_command(self) -> list[object]:
        return [
            *self.configure_arguments(suppress_dev_warnings=True),
            *self.static_install_arguments(),
            f"-DCMAKE_PROJECT_grpc_INCLUDE:FILEPATH={DEPENDENCY_LOADER}",
            f"-D_forge_tls_deps_dir:PATH={self.deps_config}",
            f"-D_forge_tls_deps_profile:STRING={self.args.build_type}",
            "-D_forge_tls_consumer:STRING=gRPC",
            "-DCMAKE_FIND_PACKAGE_PREFER_CONFIG=ON",
            "-DBUILD_TESTING=OFF",
            "-DgRPC_INSTALL=ON",
            "-DgRPC_BUILD_TESTS=OFF",
            "-DgRPC_BUILD_CODEGEN=ON",
            "-DgRPC_BUILD_GRPC_CPP_PLUGIN=ON",
            "-DgRPC_BUILD_GRPCPP_OTEL_PLUGIN=OFF",
            "-DgRPC_DOWNLOAD_ARCHIVES=OFF",
            "-DgRPC_ABSL_PROVIDER=package",
            "-DgRPC_PROTOBUF_PROVIDER=module",
            "-DgRPC_CARES_PROVIDER=module",
            "-DgRPC_RE2_PROVIDER=module",
            "-DgRPC_ZLIB_PROVIDER=package",
            "-DgRPC_SSL_PROVIDER=package",
            "-DgRPC_BENCHMARK_PROVIDER=none",
            "-Dprotobuf_INSTALL=ON",
            "-Dprotobuf_BUILD_TESTS=OFF",
            "-Dprotobuf_BUILD_CONFORMANCE=OFF",
            "-Dprotobuf_BUILD_EXAMPLES=OFF",
            "-DCARES_BUILD_TESTS=OFF",
            "-DCARES_BUILD_CONTAINER_TESTS=OFF",
            "-DRE2_BUILD_TESTING=OFF",
        ]

    def install(
        self, components=(), *, prefix: Path | None = None, destdir: Path | None = None
    ) -> None:
        super().install(components, prefix=prefix, destdir=destdir)
        install_prefix = prefix or self.install_prefix
        destination = install_prefix if destdir is None else destdir_path(destdir, install_prefix)
        config = destination / "lib" / "cmake" / "grpc" / "gRPCConfig.cmake"
        profile = self.args.build_type
        # A staged gRPC package can also be consumed before deps and gRPC
        # share an installation prefix. Publication relocates the stage path.
        shutil.copyfile(DEPENDENCY_LOADER, config.with_name(DEPENDENCY_LOADER.name))
        for consumer, path in (
            ("gRPC", config),
            ("Protobuf", config.parent.parent / "protobuf/protobuf-config.cmake"),
            ("utf8_range", config.parent.parent / "utf8_range/utf8_range-config.cmake"),
        ):
            preamble = (
                f'set(_forge_tls_consumer "{consumer}")\n'
                f'set(_forge_tls_deps_profile "{profile}")\n'
                'set(_forge_tls_deps_dir "${CMAKE_CURRENT_LIST_DIR}/../zeta_deps")\n'
                'if(NOT EXISTS "${_forge_tls_deps_dir}/absl-config.cmake")\n'
                f'  set(_forge_tls_deps_dir "{self.deps_config.as_posix()}")\n'
                'endif()\n'
                'include("${CMAKE_CURRENT_LIST_DIR}/../grpc/ForgeConanTls.cmake")\n'
                'unset(_forge_tls_deps_dir)\nunset(_forge_tls_deps_profile)\nunset(_forge_tls_consumer)\n'
            )
            contents = path.read_text(encoding="utf-8")
            if consumer == "Protobuf":
                lookup = "find_package(utf8_range CONFIG)"
                if contents.count(lookup) != 1:
                    raise RuntimeError(f"Protobuf dependency lookup changed in {path}")
                pinned = 'include("${CMAKE_CURRENT_LIST_DIR}/../utf8_range/utf8_range-config.cmake")'
                contents = contents.replace(lookup, pinned)
            path.write_text(preamble + contents, encoding="utf-8")
        # The bundled RE2 installs its archive via CMake, but its .pc file
        # is normally installed only by the upstream Makefile.
        pkgconfig = destination / "lib/pkgconfig"
        template = (self.source_dir / "third_party/re2/re2.pc").read_text(encoding="utf-8")
        (pkgconfig / "re2.pc").write_text(
            template.replace("@includedir@", "${pcfiledir}/../../include")
            .replace("@libdir@", "${pcfiledir}/.."), encoding="utf-8",
        )
        for path in pkgconfig.glob("grpc*.pc"):
            contents = path.read_text(encoding="utf-8")
            path.write_text(
                re.sub(
                    r"(?m)^Requires\.private:.*$",
                    lambda line: re.sub(
                        r"\b(?:openssl|zlib)\b",
                        lambda package: f"zeta-forge-{package[0]}-{profile.lower()}",
                        line[0],
                    ),
                    contents,
                ),
                encoding="utf-8",
            )
