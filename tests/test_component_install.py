"""Exercise CMake component installation against isolated publication trees."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "common"))

from test_native_recovery import STOPPED, run_child, stage
from zeta_forge.build_contract import Request
from zeta_forge.cmake_builder import CMakeProjectBuilder, CommonBuildArgs
from zeta_forge.cmake_engine import CMakeEngine
from zeta_forge.config import load_repo_config
from zeta_forge.native_publish import publish
from zeta_forge.native_transaction import STATE_PATH


class ComponentBuilder(CMakeProjectBuilder):
    uses_conan = False
    configure_command = CMakeProjectBuilder.workspace_arguments

    @property
    def source_dir(self) -> Path:
        return self.script_dir


@unittest.skipUnless(os.name == "posix" and shutil.which("cmake") and shutil.which("ninja"), "POSIX CMake")
class ComponentInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="install component ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.config = replace(load_repo_config(ROOT / "zbuild.py"), install_root=self.root)
        self.names = ("probe",)

    def component(self, body: str, profile: str = "release") -> tuple[CMakeEngine, ComponentBuilder, Request]:
        (self.source / "CMakeLists.txt").write_text(
            "cmake_minimum_required(VERSION 3.20)\nproject(probe NONE)\nadd_custom_target(probe)\n" + body
        )
        builder = ComponentBuilder(
            script_path=self.source / "zbuild.py", repo_config=self.config, args=CommonBuildArgs(profile.title()),
        )
        engine = CMakeEngine(
            self.source, lambda request, names: builder, self.names, test_targets=lambda names: names,
            components={"probe": self.names},
        )
        return engine, builder, Request("install", profile, 1, None)

    def test_install_uses_recovered_inputs(self) -> None:
        prefix = self.root / "Release"
        old = stage(self.root, "old")
        stage(self.root, "new")
        publish(prefix, self.root, (("nng", "release", old),))
        self.assertEqual(run_child(self.root, "partial"), STOPPED)
        engine, builder, request = self.component("""
configure_file("${CMAKE_INSTALL_PREFIX}/lib/a" "${CMAKE_BINARY_DIR}/linked" COPYONLY)
install(FILES "${CMAKE_BINARY_DIR}/linked" DESTINATION lib COMPONENT probe)
""")
        pending = prefix / STATE_PATH / "pending"
        with self.subTest(action="doctor"), self.assertRaisesRegex(RuntimeError, "pending"):
            engine.preflight(replace(request, action="doctor"), self.names)
        self.assertTrue(pending.is_dir())
        reads = []
        with mock.patch.object(builder, "validate", side_effect=lambda: reads.append((prefix / "lib/a").read_bytes())):
            engine.preflight(request, self.names)
            engine.execute(request, self.names)
        self.assertEqual((prefix / "lib/linked").read_bytes(), b"old")
        self.assertEqual(reads, [b"old"])

    def test_lock_during_build_is_profile_local_and_released_on_interrupt(self) -> None:
        import fcntl

        engine, builder, request = self.component("")
        lock = builder.install_prefix / STATE_PATH / "writer.lock"
        other = self.root / "Debug" / STATE_PATH / "writer.lock"
        other.parent.mkdir(parents=True)
        lock.parent.mkdir(parents=True)

        def interrupt(*args, **kwargs):
            with other.open("a+b") as free, lock.open("a+b") as busy:
                fcntl.flock(free, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(busy, fcntl.LOCK_EX | fcntl.LOCK_NB)
            raise KeyboardInterrupt

        with mock.patch.object(builder, "build", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            engine.execute(request, self.names)
        with lock.open("a+b") as free:
            fcntl.flock(free, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_validate_all_destinations_before_writing(self) -> None:
        (self.source / "component.h").write_text("debug")
        engine, builder, request = self.component("""
install(FILES component.h DESTINATION lib COMPONENT probe)
install(FILES component.h DESTINATION include/probe COMPONENT probe)
""", "debug")
        prefix = builder.install_prefix
        dest = prefix / "include/probe"
        dest.parent.mkdir(parents=True)
        for target in ("Release/include/probe", "external"):
            with self.subTest(target=target):
                other = self.root / target
                other.mkdir(parents=True)
                header = other / "component.h"
                header.write_text("release")
                dest.symlink_to(other)
                with self.assertRaisesRegex(RuntimeError, "Unsafe"):
                    engine.execute(request, self.names)
                self.assertEqual(header.read_text(), "release")
                self.assertFalse((prefix / "lib/component.h").exists())
                dest.unlink()

    @unittest.skipUnless(shutil.which("cc") and shutil.which("readelf"), "ELF shared library fixture")
    def test_versioned_exports_keep_directory_mode_and_install_rpath(self) -> None:
        import subprocess

        (self.source / "sample.c").write_text("int sample(void) { return 0; }\n")
        engine, builder, request = self.component("""
enable_language(C)
add_library(sample SHARED sample.c)
add_dependencies(probe sample)
set_target_properties(sample PROPERTIES VERSION 1.0 SOVERSION 1 INSTALL_RPATH "$ORIGIN")
install(TARGETS sample EXPORT sampleTargets LIBRARY DESTINATION lib COMPONENT probe)
install(EXPORT sampleTargets NAMESPACE sample:: DESTINATION lib/cmake/sample COMPONENT probe)
""")
        lib = builder.install_prefix / "lib"
        lib.mkdir(parents=True)
        lib.chmod(0o750)
        engine.execute(request, self.names)
        package = lib / "cmake/sample"
        main = package / "sampleTargets.cmake"
        release = package / "sampleTargets-release.cmake"
        stale = package / "sampleTargets-debug.cmake"
        stale.write_text(release.read_text().replace("Release", "Debug").replace("RELEASE", "DEBUG"))
        unrelated = package / "sampleTargets-user.cmake"
        unrelated.write_text("user")
        main.write_text(main.read_text() + "# previous revision\n")
        engine.execute(request, self.names)
        self.assertFalse(stale.exists())
        self.assertEqual(unrelated.read_text(), "user")
        self.assertTrue(release.is_file())
        self.assertEqual(lib.stat().st_mode & 0o777, 0o750)
        self.assertEqual(os.readlink(lib / "libsample.so"), "libsample.so.1")
        self.assertEqual(os.readlink(lib / "libsample.so.1"), "libsample.so.1.0")
        dynamic = subprocess.check_output(["readelf", "-d", lib / "libsample.so"], text=True)
        self.assertIn("[$ORIGIN]", dynamic)
        self.assertFalse((builder.install_prefix / STATE_PATH / "owners.json").exists())

    def test_refuse_owned_and_symlink_leaves(self) -> None:
        (self.source / "a").write_text("other")
        engine, builder, request = self.component("install(FILES a DESTINATION lib COMPONENT probe)\n")
        prefix = builder.install_prefix
        leaf = prefix / "lib/a"
        leaf.parent.mkdir(parents=True)
        leaf.symlink_to(self.source / "a")
        with self.assertRaisesRegex(RuntimeError, "Unsafe"):
            engine.execute(request, self.names)
        leaf.unlink()
        publish(prefix, self.root, (("nng", "release", stage(self.root, "old")),))
        index = prefix / STATE_PATH / "owners.json"
        before = index.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "ownership"):
            engine.execute(request, self.names)
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(leaf.read_text(), "old")
