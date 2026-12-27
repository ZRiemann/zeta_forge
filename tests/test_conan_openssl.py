from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

FORGE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FORGE_ROOT / "common"))
sys.path.insert(0, str(FORGE_ROOT))

from zeta_forge.conan_openssl import (  # noqa: E402
    package_from_generators,
    read_openssl_manifest,
    write_openssl_manifest,
)
from zeta_forge.conan_state import write_json
from zeta_forge.install_layout import InstallLayout
from zeta_forge.native_artifacts import RECEIPT_NAME, make_receipt
from zeta_forge.native_publish import publish
from zeta_forge.rust_workspace import (  # noqa: E402
    _native_environment,
)

from builder.deps.project import DepsBuilder  # noqa: E402


class ConanOpensslTests(unittest.TestCase):
    def create_package(self, root: Path) -> Path:
        package_dir = root / "package"
        for relative in ("include/openssl/ssl.h", "lib/libssl.a", "lib/libcrypto.a"):
            path = package_dir / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        return package_dir

    def install_manifest(self, root: Path, package_dir: Path, profile: str = "release") -> None:
        install_dir = root / profile / "lib/cmake/zeta_deps"
        install_dir.mkdir(parents=True)
        write_openssl_manifest(install_dir, "3.6.2", package_dir)
        stage = root / profile
        write_json(stage / RECEIPT_NAME, make_receipt(
            stage, "deps", profile, sources=[], conan=None, references=[], dependencies={},
        ))
        publish(root / profile.title(), root, (("deps", profile, stage),))

    def test_generated_metadata_produces_matching_package(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package_dir = self.create_package(root)
            generators = root / "generators"
            generators.mkdir()
            (generators / "OpenSSL-release-x86_64-data.cmake").write_text(
                f'set(openssl_PACKAGE_FOLDER_RELEASE "{package_dir}")\n'
                'set(openssl_SYSTEM_LIBS_RELEASE dl pthread)\n'
                'set(openssl_OpenSSL_Crypto_DEPENDENCIES_RELEASE ZLIB::ZLIB)\n',
                encoding="utf-8",
            )
            (package_dir / "lib/libz.a").touch()
            (generators / "ZLIB-release-x86_64-data.cmake").write_text(
                f'set(zlib_PACKAGE_FOLDER_RELEASE "{package_dir}")\n'
                'set(zlib_SYSTEM_LIBS_RELEASE )\n', encoding="utf-8",
            )
            (generators / "ZLIBConfigVersion.cmake").write_text(
                'set(PACKAGE_VERSION "1.4")\n', encoding="utf-8",
            )
            (generators / "OpenSSLConfigVersion.cmake").write_text(
                'set(PACKAGE_VERSION "3.6.2")\n', encoding="utf-8"
            )
            (generators / "conan_toolchain.cmake").write_text("set(BUILD_SETTING 1)\n")
            version, discovered = package_from_generators(generators, "Release")
            self.assertEqual((version, discovered), ("3.6.2", package_dir))
            self.install_manifest(root, discovered)
            self.assertEqual(read_openssl_manifest(root / "Release"), package_dir)

            builder = DepsBuilder(
                script_path=FORGE_ROOT / "builder/deps/project.py",
                repo_config=SimpleNamespace(),
                args=SimpleNamespace(build_type="Release", stage_prefix=root / "installed"),
            )
            builder.generators_dir = generators
            with (
                mock.patch.object(builder, "install_rapidjson_config"),
                mock.patch.object(builder, "install_boost_findboost_compat"),
                mock.patch("zeta_forge.conan_abseil.install_pkgconfig"),
            ):
                builder.install()
            self.assertEqual(read_openssl_manifest(root / "installed"), package_dir)
            self.assertFalse((root / "installed/lib/cmake/zeta_deps/conan_toolchain.cmake").exists())
            stage = root / "installed"
            write_json(stage / RECEIPT_NAME, make_receipt(
                stage, "deps", "release", sources=[], conan=None,
                references=[{"kind": "openssl", "path": str(package_dir)}], dependencies={},
            ))
            publish(root / "published/Release", root, (("deps", "release", stage),))
            self.assertEqual(read_openssl_manifest(root / "published/Release"), package_dir)
            pkgconfig = root / "published/Release/lib/pkgconfig"
            self.assertIn(
                "Requires.private: zeta-forge-zlib-release",
                (pkgconfig / "zeta-forge-openssl-release.pc").read_text(),
            )
            self.assertIn(str(package_dir / "lib/libz.a"), (pkgconfig / "zeta-forge-zlib-release.pc").read_text())

    def test_missing_manifest_and_library_fail(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(RuntimeError, "install deps --profile release"):
                read_openssl_manifest(root / "Release")
            package_dir = self.create_package(root)
            self.install_manifest(root, package_dir)
            (package_dir / "lib/libcrypto.a").unlink()
            with self.assertRaisesRegex(RuntimeError, "libcrypto.a"):
                read_openssl_manifest(root / "Release")

    def test_native_environment_uses_one_conan_package(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package_dir = self.create_package(root)
            self.install_manifest(root, package_dir)
            project = SimpleNamespace(native_dependencies=("openssl-conan",), source_patches=())
            config = SimpleNamespace(env={"TEST_ENV": "1"}, layout=lambda kind: InstallLayout(root, kind))
            environment = _native_environment(project, config, build_type="Release")
            self.assertEqual(environment["OPENSSL_DIR"], str(package_dir))
            self.assertEqual(environment["OPENSSL_LIB_DIR"], str(package_dir / "lib"))
            self.assertEqual(environment["OPENSSL_INCLUDE_DIR"], str(package_dir / "include"))
            self.assertEqual(environment["OPENSSL_STATIC"], "1")
            self.assertEqual(environment["OPENSSL_NO_VENDOR"], "1")
            self.assertEqual(environment["TEST_ENV"], "1")

    def test_profile_and_root_pin_native_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            project = SimpleNamespace(native_dependencies=("openssl-conan", "nng"), source_patches=())
            flags = set()
            for root in (Path(directory) / "a", Path(directory) / "b"):
                config = SimpleNamespace(env={}, layout=lambda kind, root=root: InstallLayout(root, kind))
                for profile in ("release", "debug"):
                    kind = profile.title()
                    package = self.create_package(root / f"conan-{profile}")
                    self.install_manifest(root, package, profile)
                    with self.assertRaisesRegex(RuntimeError, "install nng"):
                        _native_environment(project, config, build_type=kind)
                    stage = root / f"nng-{profile}"
                    for name in ("include/nng/nng.h", "lib/libnng.a"):
                        path = stage / name
                        path.parent.mkdir(parents=True)
                        path.touch()
                    write_json(stage / RECEIPT_NAME, make_receipt(
                        stage, "nng", profile, sources=[], conan=None, references=[], dependencies={},
                    ))
                    publish(root / kind, root, (("nng", profile, stage),))
                    env = _native_environment(project, config, build_type=kind)
                    self.assertEqual(env["NNG_DIR"], str(root / kind))
                    self.assertEqual(env["OPENSSL_DIR"], str(package))
                    flags.add(env["RUSTFLAGS"])
                    for field in ("DIR", "STATIC", "NO_VENDOR", "LIB_DIR", "INCLUDE_DIR"):
                        name = f"X86_64_UNKNOWN_LINUX_GNU_NNG_{field}"
                        config.env[name] = "0"
                        with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, name):
                            _native_environment(project, config, build_type=kind)
                        config.env.clear()
                    config.env["NNG_DIR"] = "/wrong"
                    with self.assertRaisesRegex(RuntimeError, "NNG_DIR"):
                        _native_environment(project, config, build_type=kind)
                    config.env.clear()
                    (root / kind / "lib/cmake/zeta_deps/openssl-native.json").write_text("{}")
                    with self.assertRaisesRegex(RuntimeError, "modified Forge deps"):
                        _native_environment(project, config, build_type=kind)
            self.assertEqual(len(flags), 4)

    def test_nng_dir_requires_lib_and_a_completed_publication(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stage = root / "stage"
            for relative in ("include/nng/nng.h", "lib64/libnng.a"):
                path = stage / relative
                path.parent.mkdir(parents=True)
                path.touch()
            write_json(stage / RECEIPT_NAME, make_receipt(
                stage, "nng", "debug", sources=[], conan=None, references=[], dependencies={},
            ))
            publish(root / "Debug", root, (("nng", "debug", stage),))
            project = SimpleNamespace(native_dependencies=("nng",), source_patches=())
            config = SimpleNamespace(env={}, layout=lambda kind: InstallLayout(root, kind))
            with self.assertRaisesRegex(RuntimeError, "lib/libnng.a"):
                _native_environment(project, config, build_type="Debug")
            pending = root / "Debug/share/zeta_forge/native/pending"
            pending.mkdir()
            with self.assertRaisesRegex(RuntimeError, "pending"):
                _native_environment(project, config, build_type="Debug")
            self.assertTrue(pending.is_dir())

    def test_conflicting_overrides_fail(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package_dir = self.create_package(root)
            self.install_manifest(root, package_dir)
            project = SimpleNamespace(native_dependencies=("openssl-conan",))
            for name in ("OPENSSL_DIR", "OPENSSL_LIBS", "X86_64_UNKNOWN_LINUX_GNU_OPENSSL_LIB_DIR"):
                config = SimpleNamespace(env={name: "/usr"}, layout=lambda kind: InstallLayout(root, kind))
                with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, name):
                    _native_environment(project, config, build_type="Release")


if __name__ == "__main__":
    unittest.main()
