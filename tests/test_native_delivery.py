"""Small native fixture and staging-policy tests, never third-party builds."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "common"))

from test_build_contract import request
from zeta_forge import native_artifacts, native_transaction
from zeta_forge.build_cli import Product, Project, cli, select
from zeta_forge.build_ops import destdir_path, relocate_installed_metadata
from zeta_forge.cmake_builder import CMakeProjectBuilder, CommonBuildArgs
from zeta_forge.cmake_engine import CMAKE_ACTIONS, CMakeEngine
from zeta_forge.conan_state import write_json
from zeta_forge.native_artifacts import make_receipt

from builder.grpc.project import GrpcBuilder
from builder.project import ForgeEngine
from builder.project import project as forge_project


def seed_stage(engine: ForgeEngine, name: str, dependencies: dict[str, str] | None = None) -> Path:
    req = request("build")
    stage = engine.staging(req, name)
    stage.mkdir(parents=True)
    (stage / "old.a").write_bytes(b"old")
    write_json(
        engine.build_stamp(req, name),
        make_receipt(
            stage, name, req.profile, sources=[], conan=None, references=[], dependencies=dependencies or {},
        ),
    )
    return stage


class FixtureBuilder(CMakeProjectBuilder):
    uses_conan = False
    project_name = "fixture"
    missing_source_hint = "temporary fixture"

    @property
    def source_dir(self) -> Path:
        return self.script_dir

    def configure_command(self) -> list[object]:
        return [
            "cmake",
            "-S",
            self.source_dir,
            "-B",
            self.build_dir,
            "-G",
            "Ninja",
            f"-DCMAKE_BUILD_TYPE={self.args.build_type}",
            f"-DCMAKE_INSTALL_PREFIX={self.install_prefix}",
        ]


@unittest.skipUnless(
    all(shutil.which(tool) for tool in ("cmake", "ninja", "cc")),
    "gRPC package fixture tools unavailable",
)
class GrpcPackageTests(unittest.TestCase):
    def test_package_resolution_for_build_and_installed_consumer(self) -> None:
        with tempfile.TemporaryDirectory(prefix="forge-grpc-deps-") as directory:
            root = Path(directory)
            grpc = root / "grpc"
            for name in ("abseil-cpp", "cares/cares", "grpc-proto", "protobuf", "re2"):
                (grpc / "third_party" / name).mkdir(parents=True)
            (grpc / "third_party/re2/re2.pc").write_text("libdir=@libdir@\nincludedir=@includedir@\n")
            (grpc / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.22)\n"
                "project(grpc C)\n"
                "find_package(ZLIB REQUIRED)\nfind_package(OpenSSL REQUIRED)\n"
                "install(FILES gRPCConfig.cmake DESTINATION lib/cmake/grpc)\n"
                "install(FILES protobuf-config.cmake DESTINATION lib/cmake/protobuf)\n"
                "install(FILES utf8_range-config.cmake DESTINATION lib/cmake/utf8_range)\n"
                "install(FILES grpc.pc DESTINATION lib/pkgconfig)\n",
                encoding="utf-8",
            )
            (grpc / "gRPCConfig.cmake").write_text(
                "add_library(gRPC::grpc++ INTERFACE IMPORTED)\n"
                "target_link_libraries(gRPC::grpc++ INTERFACE OpenSSL::SSL ZLIB::ZLIB Threads::Threads)\n",
                encoding="utf-8",
            )
            (grpc / "protobuf-config.cmake").write_text(
                "if(NOT TARGET utf8_range)\n  find_package(utf8_range CONFIG)\nendif()\n"
            )
            (grpc / "utf8_range-config.cmake").write_text(
                "add_library(utf8_range::utf8_range INTERFACE IMPORTED)\n",
                encoding="utf-8",
            )
            (grpc / "grpc.pc").write_text(
                "Requires.private: libcares openssl re2 zlib\n", encoding="utf-8",
            )
            source_config = ForgeEngine(ROOT / "zbuild.py").config
            config = replace(
                source_config,
                install_root=root / "published",
                source_dirs={**source_config.source_dirs, "ZETA_GRPC_SRC_DIR": grpc},
            )
            builder = GrpcBuilder(
                script_path=root / "builder/grpc/project.py", repo_config=config,
                args=CommonBuildArgs("Release", deps_stage=root / "deps"),
            )
            builder.deps_config.mkdir(parents=True)
            for package, recipe, targets in (
                ("absl", "abseil", ("absl::strings", "absl::int128")),
                ("ZLIB", "zlib", ("ZLIB::ZLIB",)),
                ("OpenSSL", "openssl", ("OpenSSL::SSL", "OpenSSL::Crypto")),
            ):
                folder = root / recipe
                (builder.deps_config / f"{package}-release-test-data.cmake").write_text(
                    f'set({recipe}_LIBRARY_TYPE_RELEASE STATIC)\n'
                    f'set({recipe}_PACKAGE_FOLDER_RELEASE "{folder}")\n',
                    encoding="utf-8",
                )
                target_lines = []
                for target in targets:
                    target_lines.extend((
                        f"if(NOT TARGET {target})\n",
                        f"add_library({target} INTERFACE IMPORTED)\n",
                        f'target_link_directories({target} INTERFACE "$<$<CONFIG:Release>:{folder}/lib>")\n',
                        "endif()\n",
                    ))
                filename = "absl-config.cmake" if package == "absl" else f"{package}Config.cmake"
                (builder.deps_config / filename).write_text(
                    "".join(target_lines), encoding="utf-8",
                )
            self.assertIn("-DgRPC_ABSL_PROVIDER=package", builder.configure_command())
            builder.prepare()
            builder.install()
            self.assertEqual(
                (builder.install_prefix / "lib/pkgconfig/re2.pc").read_text(),
                "libdir=${pcfiledir}/..\nincludedir=${pcfiledir}/../../include\n",
            )
            self.assertEqual(
                (builder.install_prefix / "lib/pkgconfig/grpc.pc").read_text(),
                "Requires.private: libcares zeta-forge-openssl-release re2 zeta-forge-zlib-release\n",
            )
            shared = builder.install_prefix / "lib/cmake/zeta_deps"
            shared.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(builder.deps_config, shared)

            consumer = root / "consumer"
            consumer.mkdir()
            project = consumer / "CMakeLists.txt"
            preamble = "cmake_minimum_required(VERSION 3.22)\nproject(consumer C)\n"
            invocation = [
                "cmake", "-S", str(consumer), "-B", str(consumer / "build"),
                "-DCMAKE_BUILD_TYPE=Release", f"-DCMAKE_PREFIX_PATH={builder.install_prefix}",
            ]
            project.write_text(
                preamble + "find_package(Protobuf CONFIG REQUIRED)\nfind_package(gRPC CONFIG REQUIRED)\n"
                "if(NOT TARGET OpenSSL::Crypto OR NOT TARGET ZLIB::ZLIB OR "
                "NOT TARGET absl::strings OR NOT TARGET utf8_range::utf8_range OR NOT TARGET Threads::Threads)\n"
                '  message(FATAL_ERROR "Missing shared dependencies")\nendif()\n',
                encoding="utf-8",
            )
            result = subprocess.run(invocation, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            project.write_text(
                preamble + "find_package(ZLIB CONFIG REQUIRED)\n"
                "find_package(OpenSSL CONFIG REQUIRED)\nfind_package(gRPC CONFIG REQUIRED)\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [*invocation, f"-DCMAKE_PREFIX_PATH={builder.install_prefix};{shared}"],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            project.write_text(
                preamble + "add_library(OpenSSL::SSL INTERFACE IMPORTED)\n"
                "find_package(gRPC CONFIG REQUIRED)\n",
                encoding="utf-8",
            )
            result = subprocess.run(invocation, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("already defined by a different provider", result.stderr)

            project.write_text(
                preamble + "add_library(absl::strings INTERFACE IMPORTED)\n"
                "find_package(Protobuf CONFIG REQUIRED)\n"
            )
            result = subprocess.run(invocation, capture_output=True, text=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("absl::strings is already defined by a different provider", result.stderr)


class NativeDeliveryTests(unittest.TestCase):
    def test_workspace_preparation_upgrades_only_affected_published_targets(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zbuild-prepare-") as directory:
            engine = ForgeEngine(ROOT / "zbuild.py")
            engine.root = Path(directory)
            prefix = engine.root / "published"
            engine.config = replace(engine.config, install_root=prefix)
            prefix /= "Release"
            source = {"path": str(engine.root), "revision": "fixture", "dirty": False}

            def stage(name: str, content: str, profile: str = "release") -> None:
                build = request("build", profile)
                path = engine.staging(build, name)
                path.mkdir(parents=True, exist_ok=True)
                (path / f"{profile}-{name}.a").write_text(content, encoding="utf-8")
                dependencies = {
                    dep: engine.require_built(build, dep)["artifact_id"]
                    for dep in engine.registrations[name].spec.prerequisites
                }
                receipt = make_receipt(
                    path, name, profile, sources=[source], conan=None, references=[], dependencies=dependencies,
                )
                write_json(engine.build_stamp(build, name), receipt)

            stage("deps", "old debug deps", "debug")
            stage("grpc", "old debug grpc", "debug")
            engine.execute(request("install", "debug"), ("deps", "grpc"))
            stage("grpc", "unpublished debug grpc", "debug")

            # Keep an unselected stage even when preparing a fresh Release prefix.
            build = request("build")
            stage("deps", "old release deps")
            stage("folly", "old release folly")
            stage("grpc", "old release grpc")

            def stage_build(build_request, _plan, name):
                stage(name, f"{deps_content} {name}", build_request.profile)

            with (
                mock.patch.object(engine, "preflight"),
                mock.patch.object(engine, "builder", return_value=SimpleNamespace(source_dir=engine.root)),
                mock.patch.object(native_artifacts, "source_identity", return_value=source),
                mock.patch.object(engine, "stage_build", side_effect=stage_build) as built,
                mock.patch.object(engine, "_publish_plan", wraps=engine._publish_plan) as published,
            ):
                base_targets = ("deps", "hpx", "nng")
                deps_content = "old release"
                engine.prepare_install(build, base_targets)
                self.assertEqual([call.args[2] for call in built.call_args_list], list(base_targets))
                self.assertEqual(published.call_args.args[0].publish_scope, base_targets)
                self.assertFalse((prefix / "release-folly.a").exists())
                engine.execute(request("install"), ("grpc", "folly"))
                previous = (prefix / native_transaction.STATE_PATH / "owners.json").read_bytes()

                deps_content = "new release"
                stage("deps", f"{deps_content} deps")
                stage("hpx", "already staged HPX with the new deps")
                old_folly = engine.staging(build, "folly") / "release-folly.a"
                old_folly.write_text("damaged stage", encoding="utf-8")

                def fail_grpc(build_request, plan, name):
                    if name == "grpc":
                        raise RuntimeError("build failed before publication")
                    stage_build(build_request, plan, name)

                built.side_effect = fail_grpc
                with self.assertRaisesRegex(RuntimeError, "build failed before publication"):
                    engine.prepare_install(build, base_targets)
                self.assertEqual((prefix / native_transaction.STATE_PATH / "owners.json").read_bytes(), previous)

                built.reset_mock()
                built.side_effect = stage_build
                published.reset_mock()
                engine.prepare_install(build, base_targets)
                self.assertEqual([call.args[2] for call in built.call_args_list], ["deps", "grpc", "folly"])
                published.assert_called_once()
                self.assertEqual(
                    published.call_args.args[0].publish_scope, ("deps", "grpc", "hpx", "folly", "nng"),
                )
                self.assertEqual((prefix / "release-deps.a").read_text(), "new release deps")
                self.assertEqual((prefix / "release-hpx.a").read_text(), "already staged HPX with the new deps")
                self.assertEqual((prefix / "release-grpc.a").read_text(), "new release grpc")
                self.assertEqual((prefix / "release-folly.a").read_text(), "new release folly")
                self.assertEqual((prefix.parent / "Debug/debug-grpc.a").read_text(), "old debug grpc")

                built.reset_mock()
                published.reset_mock()
                engine.prepare_install(build, base_targets)
                self.assertEqual([call.args[2] for call in built.call_args_list], ["deps"])
                self.assertEqual(published.call_args.args[0].publish_scope, base_targets)

    def test_grpc_requires_external_proto_submodule(self) -> None:
        with tempfile.TemporaryDirectory(prefix="grpc-source-") as directory:
            source = Path(directory)
            for dependency in (
                "abseil-cpp", "cares/cares", "protobuf", "re2",
            ):
                (source / "third_party" / dependency).mkdir(parents=True)
            engine = ForgeEngine(ROOT / "zbuild.py")
            config = replace(
                engine.config,
                source_dirs={**engine.config.source_dirs, "ZETA_GRPC_SRC_DIR": source},
            )
            builder = GrpcBuilder(
                script_path=ROOT / "builder/grpc/project.py",
                repo_config=config,
                args=CommonBuildArgs("Release"),
            )

            with self.assertRaisesRegex(RuntimeError, "third_party/grpc-proto") as error:
                builder.validate()
            self.assertIn("git submodule update --init --recursive 3rd/grpc", str(error.exception))

            (source / "third_party/grpc-proto").mkdir()
            builder.validate()

    @unittest.skipUnless(
        all(shutil.which(tool) for tool in ("cmake", "ninja", "cc")),
        "native fixture tools unavailable",
    )
    def test_selected_install_and_engineering_unit_cleanup(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zbuild-fixture-") as directory:
            root = Path(directory)
            (root / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
            (root / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.20)\nproject(fixture C)\n"
                "add_executable(one main.c)\nadd_executable(two main.c)\n"
                "enable_testing()\nadd_test(NAME correctness COMMAND one)\n"
                "install(TARGETS one RUNTIME DESTINATION bin COMPONENT one)\n"
                "install(TARGETS two RUNTIME DESTINATION bin COMPONENT two)\n",
                encoding="utf-8",
            )
            config = replace(ForgeEngine(ROOT / "zbuild.py").config, install_root=root / "install")

            def factory(req, names):
                return FixtureBuilder(
                    script_path=root / "zbuild.py",
                    repo_config=config,
                    args=CommonBuildArgs(req.cmake_profile),
                )

            engine = CMakeEngine(
                root,
                factory,
                ("one", "two"),
                test_targets=lambda names: ("one",),
                components={"one": ("one",), "two": ("two",)},
            )
            project = Project(
                "fixture",
                tuple(
                    Product(name, "cmake", "fixture", (*CMAKE_ACTIONS, "install"))
                    for name in ("one", "two")
                ),
                {"cmake": engine},
                ("one",),
            )
            before = sorted(root.rglob("*"))
            self.assertEqual(cli(project, ["rebuild", "one", "--dry-run"]), 0)
            self.assertEqual(sorted(root.rglob("*")), before)
            self.assertEqual(cli(project, ["install", "one", "--profile", "debug"]), 0)
            self.assertTrue((root / "install/Debug/bin/one").is_file())
            self.assertFalse((root / "install/Debug/bin/two").exists())
            self.assertFalse((root / "build/Debug/two").exists())
            self.assertEqual(cli(project, ["test", "one", "--profile", "debug"]), 0)
            (root / "build/Release").mkdir()
            (root / "build/Release/keep").touch()
            (root / "data").mkdir()
            self.assertEqual(cli(project, ["clean", "one", "--profile", "debug"]), 0)
            self.assertFalse((root / "build/Debug").exists())
            self.assertTrue((root / "build/Release/keep").exists())
            self.assertTrue((root / "install/Debug/bin/one").exists())
            self.assertTrue((root / "data").is_dir())

    def test_forge_install_does_not_publish_unselected_dependency(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zbuild-install-") as directory:
            engine = ForgeEngine(ROOT / "zbuild.py")
            engine.root = Path(directory)
            engine.config = replace(engine.config, install_root=engine.root / "published")
            seed_stage(engine, "deps")
            deps = engine.require_built(request("build"), "deps")
            seed_stage(engine, "grpc", {"deps": deps["artifact_id"]})
            seed_stage(engine, "folly", {"deps": deps["artifact_id"]})
            with (
                mock.patch.object(engine, "builder", side_effect=AssertionError("builder used")),
                mock.patch("builder.native_engine.require_command", side_effect=AssertionError("tool used")),
            ):
                engine.preflight(request("install"), ("folly",))
                with self.assertRaisesRegex(RuntimeError, "explicitly install deps"):
                    engine.execute(request("install"), ("folly",))
                with self.assertRaisesRegex(RuntimeError, "explicitly install deps"):
                    engine.execute(request("install"), ("grpc",))
                engine.execute(request("install"), ("deps",))
                engine.execute(request("install"), ("folly",))
            self.assertTrue((engine.config.layout("Release").prefix / "old.a").is_file())
            owners = engine.config.layout("Release").prefix / "share/zeta_forge/native/owners.json"
            self.assertEqual(
                set(json.loads(owners.read_text(encoding="utf-8"))["owners"]),
                {"release:deps", "release:folly"},
            )

    def test_forge_build_rebuild_and_install_share_default_targets(self) -> None:
        project = forge_project(ROOT / "zbuild.py")
        for action in ("build", "rebuild", "install"):
            with self.subTest(action=action):
                self.assertEqual(
                    tuple(product.name for product in select(project, action, ())),
                    ("deps", "grpc", "hpx", "folly", "nng"),
                )
                self.assertEqual(
                    tuple(product.name for product in select(project, action, ("nng",))),
                    ("nng",),
                )

    def test_forge_rejects_old_grpc_stage_without_a_deps_identity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zbuild-install-") as directory:
            engine = ForgeEngine(ROOT / "zbuild.py")
            engine.root = Path(directory)
            engine.config = replace(engine.config, install_root=engine.root / "published")
            seed_stage(engine, "grpc")
            with self.assertRaisesRegex(RuntimeError, "stage does not record required dependencies: deps"):
                engine.execute(request("install"), ("grpc",))
            self.assertFalse((engine.config.layout("Release").prefix / "old.a").exists())

    def test_forge_install_requires_successful_builds(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zbuild-install-") as directory:
            engine = ForgeEngine(ROOT / "zbuild.py")
            engine.root = Path(directory)
            engine.config = replace(engine.config, install_root=engine.root / "published")
            seed_stage(engine, "deps")
            deps = engine.require_built(request("build"), "deps")
            seed_stage(engine, "grpc", {"deps": deps["artifact_id"]})
            with mock.patch.object(engine, "builder", side_effect=AssertionError("builder used")):
                with self.assertRaisesRegex(RuntimeError, "build hpx --profile release"):
                    engine.execute(request("install"), ("grpc", "hpx"))
            self.assertFalse((engine.config.layout("Release").prefix / "old.a").exists())

    def test_failed_forge_build_invalidates_completion_stamp(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zbuild-build-") as directory:
            engine = ForgeEngine(ROOT / "zbuild.py")
            engine.root = Path(directory)
            nng = mock.Mock(build_dir=engine.root / "nng-build")
            nng.build_dir.mkdir()
            seed_stage(engine, "nng")
            nng.build.side_effect = RuntimeError("compile failed")
            with mock.patch.object(engine, "builder", return_value=nng):
                with self.assertRaisesRegex(RuntimeError, "compile failed"):
                    engine.execute(request("build"), ("nng",))
            self.assertFalse(engine.build_stamp(request("build"), "nng").exists())

    def test_forge_build_marks_target_after_staging(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zbuild-build-") as directory:
            engine = ForgeEngine(ROOT / "zbuild.py")
            engine.root = Path(directory)
            nng = mock.Mock(build_dir=engine.root / "nng-build", source_dir=engine.root)
            nng.build_dir.mkdir()
            stage = seed_stage(engine, "nng")

            def install(*, prefix: Path, destdir: Path) -> None:
                candidate = destdir_path(destdir, prefix)
                candidate.mkdir(parents=True)
                (candidate / "new.a").write_bytes(b"new")
                (candidate / "link.a").symlink_to("new.a")

            nng.install.side_effect = install
            with mock.patch.object(engine, "builder", return_value=nng):
                engine.execute(request("build"), ("nng",))
                engine.require_built(request("install"), "nng")
            nng.build.assert_called_once_with(jobs=2)
            self.assertEqual(nng.install.call_args.kwargs["prefix"], stage)
            self.assertFalse((stage / "old.a").exists())
            self.assertEqual((stage / "link.a").readlink(), Path("new.a"))
            (stage / "new.a").write_bytes(b"tampered")
            with self.assertRaisesRegex(RuntimeError, "contents differ"):
                engine.require_built(request("install"), "nng")

    def test_legacy_receipt_and_escaping_links_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            engine = ForgeEngine(ROOT / "zbuild.py")
            engine.root = Path(directory)
            stage = seed_stage(engine, "nng")
            (stage / "escape").symlink_to(engine.root)
            with self.assertRaisesRegex(RuntimeError, "Unsafe native stage symlink"):
                engine.require_built(request("install"), "nng")
            write_json(engine.build_stamp(request("build"), "nng"), {"target": "nng", "profile": "release"})
            with self.assertRaisesRegex(RuntimeError, "build nng --profile release"):
                engine.require_built(request("install"), "nng")

    @unittest.skipUnless(
        all(shutil.which(tool) for tool in ("cmake", "ninja", "cc")),
        "native fixture tools unavailable",
    )
    def test_installed_metadata_uses_publication_prefix(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zbuild-prefix-") as directory:
            root = Path(directory)
            stage = root / "stage"
            published = root / "published"
            (root / "main.c").write_text("int one(void) { return 1; }\n")
            (root / "library.pc.in").write_text("prefix=@CMAKE_INSTALL_PREFIX@\n")
            (root / "internal.cmake.in").write_text(
                'set(PACKAGE_PREFIX "@CMAKE_INSTALL_PREFIX@")\n'
            )
            (root / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.20)\nproject(fixture C)\n"
                "add_library(one STATIC main.c)\n"
                "configure_file(library.pc.in library.pc @ONLY)\n"
                "configure_file(internal.cmake.in internal.cmake @ONLY)\n"
                "install(TARGETS one ARCHIVE DESTINATION lib)\n"
                "install(FILES ${CMAKE_CURRENT_BINARY_DIR}/library.pc DESTINATION lib/pkgconfig)\n"
                "install(FILES ${CMAKE_CURRENT_BINARY_DIR}/internal.cmake "
                "DESTINATION lib/cmake/fixture)\n"
            )
            config = SimpleNamespace(env=dict(os.environ))
            builder = FixtureBuilder(
                script_path=root / "zbuild.py",
                repo_config=config,
                args=CommonBuildArgs("Release", stage_prefix=stage),
            )
            builder.build(jobs=2)
            builder.install(prefix=stage)
            builder.install(prefix=published)
            self.assertEqual(
                (published / "lib/pkgconfig/library.pc").read_text(), f"prefix={stage}\n"
            )
            relocate_installed_metadata(
                builder.build_dir / "install_manifest.txt", stage, published
            )
            self.assertEqual(
                (published / "lib/pkgconfig/library.pc").read_text(), f"prefix={published}\n"
            )
            self.assertEqual(
                (published / "lib/cmake/fixture/internal.cmake").read_text(),
                f'set(PACKAGE_PREFIX "{published}")\n',
            )
            self.assertTrue((published / "lib/libone.a").is_file())

    def test_metadata_relocation_rejects_manifest_escape(self) -> None:
        with tempfile.TemporaryDirectory(prefix="zbuild-prefix-") as directory:
            root = Path(directory)
            stage = root / "stage"
            published = root / "published"
            published.mkdir()
            outside = root / "outside.pc"
            outside.write_text(f"prefix={stage}\n")
            manifest = root / "install_manifest.txt"
            manifest.write_text(f"{published}/../outside.pc\n")
            with self.assertRaisesRegex(RuntimeError, "unsafe"):
                relocate_installed_metadata(manifest, stage, published)
            self.assertEqual(outside.read_text(), f"prefix={stage}\n")


if __name__ == "__main__":
    unittest.main()
