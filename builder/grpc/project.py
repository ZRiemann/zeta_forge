from __future__ import annotations

import shutil
import tarfile
import tempfile
from os.path import normpath
from pathlib import Path

from zeta_forge.build_ops import destdir_path, validate_generated_path
from zeta_forge.cmake_builder import CMakeProjectBuilder
from zeta_forge.process import CommandError, run_command
from zeta_forge.state_io import digest_json, file_digest

GRPC_SOURCE_ENV = "ZETA_GRPC_SRC_DIR"
ZLIB_SUBMODULE = "third_party/zlib"


def external_zlib_digest(source: Path) -> str:
    entries = []
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if ".git" in relative.parts:
            continue
        if path.is_symlink():
            target = path.readlink()
            staged_target = Path(normpath(relative.parent / target))
            resolved = path.resolve(strict=True)
            if (
                target.is_absolute()
                or staged_target.parts[:1] == ("..",)
                or ".git" in staged_target.parts
                or not resolved.is_relative_to(source)
            ):
                raise RuntimeError(f"zlib source symlink leaves its directory: {path}")
            entries.append((relative.as_posix(), str(target)))
        elif path.is_file():
            entries.append((relative.as_posix(), file_digest(path), path.stat().st_mode))
    return digest_json(entries)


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
        return self.repo_config.source_dir(GRPC_SOURCE_ENV)

    @property
    def zlib_stage(self) -> Path:
        return self.build_dir / "zlib-source"

    @property
    def zlib_stage_stamp(self) -> Path:
        return self.zlib_stage / ".forge-input"

    @property
    def missing_source_hint(self) -> str:
        return "Set ZETA_GRPC_SRC_DIR to a local checkout or initialize the submodule with: git submodule update --init --recursive 3rd/grpc"

    def validate(self) -> None:
        super().validate()
        required_dirs = [
            "third_party/abseil-cpp",
            "third_party/boringssl-with-bazel",
            "third_party/cares/cares",
            "third_party/grpc-proto",
            "third_party/protobuf",
            "third_party/re2",
            ZLIB_SUBMODULE,
        ]
        missing = [path for path in required_dirs if not (self.source_dir / path).is_dir()]
        if missing:
            joined = ", ".join(missing)
            raise RuntimeError(
                f"gRPC nested submodules are missing: {joined}\n"
                "Initialize them with: git submodule update --init --recursive 3rd/grpc"
            )

    def conan_install_command(self) -> list[object]:
        raise NotImplementedError

    def configure_dependencies(self) -> list[Path]:
        return [self.zlib_stage_stamp]

    def zlib_pin(self) -> str:
        result = run_command(
            ["git", "-C", self.source_dir, "ls-tree", "HEAD", "--", ZLIB_SUBMODULE],
            env=self.repo_config.env,
            capture_output=True,
            log_command=False,
        )
        metadata, _, path = result.stdout.rstrip("\n").partition("\t")
        fields = metadata.split()
        if len(fields) != 3 or fields[:2] != ["160000", "commit"] or path != ZLIB_SUBMODULE:
            raise RuntimeError(f"gRPC does not record a zlib submodule commit: {self.source_dir}")
        return fields[2]

    def prepare_dependencies(self) -> None:
        source = (self.source_dir / ZLIB_SUBMODULE).resolve()
        managed_grpc = (self.repo_config.forge_root / "3rd" / "grpc").resolve()
        use_pin = self.source_dir.resolve() == managed_grpc and (
            GRPC_SOURCE_ENV not in self.repo_config.source_overrides
        )
        pin = self.zlib_pin() if use_pin else None
        source_digest = None if pin else external_zlib_digest(source)
        identity = digest_json([str(source), pin, source_digest])
        stage = self.zlib_stage
        stamp = self.zlib_stage_stamp
        validate_generated_path(stage, self.build_root)
        if (
            (stage / "CMakeLists.txt").is_file()
            and stamp.is_file()
            and stamp.read_text(encoding="utf-8").strip() == identity
        ):
            return

        with tempfile.TemporaryDirectory(dir=self.build_dir, prefix=".zlib-source-") as directory:
            work = Path(directory)
            candidate = work / "source"
            if pin:
                archive = work / "source.tar"
                try:
                    run_command(
                        ["git", "-C", source, "archive", "--output", archive, pin],
                        env=self.repo_config.env,
                        log_command=False,
                    )
                except (CommandError, OSError) as error:
                    raise RuntimeError(
                        f"Cannot export zlib commit {pin} from {source}. {self.missing_source_hint}"
                    ) from error
                candidate.mkdir()
                with tarfile.open(archive) as exported:
                    exported.extractall(candidate, filter="data")
                # Git archives carry commit timestamps, which could predate existing objects.
                for path in candidate.rglob("*"):
                    if path.is_file() and not path.is_symlink():
                        path.touch()
            else:
                shutil.copytree(
                    source, candidate, symlinks=True, copy_function=shutil.copy,
                    ignore=shutil.ignore_patterns(".git"),
                )
                if external_zlib_digest(candidate) != source_digest:
                    raise RuntimeError(f"zlib sources changed while staging: {source}")

            if not (candidate / "CMakeLists.txt").is_file():
                raise RuntimeError(f"No zlib CMakeLists.txt in source directory: {source}")
            (candidate / stamp.name).write_text(identity + "\n", encoding="utf-8")
            backup = work / "previous"
            if stage.exists():
                stage.rename(backup)
            try:
                candidate.rename(stage)
            except BaseException:
                if backup.exists():
                    backup.rename(stage)
                raise

    def configure_command(self) -> list[object]:
        return [
            *self.configure_arguments(suppress_dev_warnings=True),
            *self.static_install_arguments(),
            "-DBUILD_TESTING=OFF",
            "-DgRPC_INSTALL=ON",
            "-DgRPC_BUILD_TESTS=OFF",
            "-DgRPC_BUILD_CODEGEN=ON",
            "-DgRPC_BUILD_GRPC_CPP_PLUGIN=ON",
            "-DgRPC_BUILD_GRPCPP_OTEL_PLUGIN=OFF",
            "-DgRPC_DOWNLOAD_ARCHIVES=OFF",
            "-DgRPC_ABSL_PROVIDER=module",
            "-DgRPC_PROTOBUF_PROVIDER=module",
            "-DgRPC_CARES_PROVIDER=module",
            "-DgRPC_RE2_PROVIDER=module",
            "-DgRPC_ZLIB_PROVIDER=module",
            f"-DZLIB_ROOT_DIR:PATH={self.zlib_stage}",
            "-DRENAME_ZCONF=ON",
            "-DgRPC_SSL_PROVIDER=module",
            "-DgRPC_BENCHMARK_PROVIDER=none",
            "-DABSL_ENABLE_INSTALL=ON",
            "-DABSL_BUILD_TESTING=OFF",
            "-DABSL_BUILD_TEST_HELPERS=OFF",
            "-Dprotobuf_INSTALL=ON",
            "-Dprotobuf_BUILD_TESTS=OFF",
            "-Dprotobuf_BUILD_CONFORMANCE=OFF",
            "-Dprotobuf_BUILD_EXAMPLES=OFF",
            "-DCARES_BUILD_TESTS=OFF",
            "-DCARES_BUILD_CONTAINER_TESTS=OFF",
            "-DRE2_BUILD_TESTING=OFF",
        ]

    def install_boringssl_fallback(self, prefix: Path) -> None:
        include_src = self.source_dir / "third_party" / "boringssl-with-bazel" / "src" / "include"
        include_dst = prefix / "include"
        lib_dst = prefix / "lib"
        lib_dst.mkdir(parents=True, exist_ok=True)

        if include_src.is_dir():
            shutil.copytree(include_src / "openssl", include_dst / "openssl", dirs_exist_ok=True)

        for lib_name in ("libssl.a", "libcrypto.a"):
            installed = lib_dst / lib_name
            if installed.exists():
                continue
            candidates = list(self.build_dir.rglob(lib_name))
            if not candidates:
                raise RuntimeError(
                    f"Unable to find built BoringSSL archive {lib_name} under {self.build_dir}"
                )
            shutil.copy2(candidates[0], installed)

    def install(
        self, components=(), *, prefix: Path | None = None, destdir: Path | None = None
    ) -> None:
        super().install(components, prefix=prefix, destdir=destdir)
        install_prefix = prefix or self.repo_config.install_prefix
        self.install_boringssl_fallback(
            install_prefix if destdir is None else destdir_path(destdir, install_prefix)
        )
