"""Profile layout and native publication contract."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "common"), str(ROOT)]

from test_build_contract import request
from zeta_forge.cmake_builder import CMakeProjectBuilder, CommonBuildArgs
from zeta_forge.config import load_repo_config
from zeta_forge.native_artifacts import RECEIPT_NAME, make_receipt
from zeta_forge.state_io import write_json

from builder.deps.project import package_helper
from builder.project import ForgeEngine


class InstallLayoutTests(unittest.TestCase):
    def test_request_scope_and_validation(self):
        with tempfile.TemporaryDirectory(prefix="install root ") as directory:
            root = Path(directory)
            with patch.dict(os.environ, {"HOME": directory}, clear=True):
                before = dict(os.environ)
                config = load_repo_config(ROOT / "zbuild.py")
                for profile in ("Debug", "Release", "Debug"):
                    layout = config.layout(profile)
                    self.assertEqual(layout.prefix, root / ".local/zetax" / profile)
                    self.assertEqual(layout.deps, layout.prefix / "lib/cmake/zeta_deps")
                self.assertFalse(config.install_root.exists())
                self.assertEqual(before, os.environ)
                for raw in ("", "relative"):
                    os.environ["ZETA_INSTALL_ROOT"] = raw
                    with self.assertRaisesRegex(ValueError, "ZETA_INSTALL_ROOT"):
                        load_repo_config(ROOT / "zbuild.py").layout("Release")
            for key in ("ZETA_INSTALL_PREFIX", "ZETA_DEPS_CMAKE_DIR"):
                with self.assertRaisesRegex(ValueError, key):
                    replace(config, env={key: directory}).layout("Release")
            (root / "Debug").symlink_to(root / "Release")
            with self.assertRaisesRegex(ValueError, "Unsafe"):
                replace(config, install_root=root).layout("Release")

    def test_publish_and_clean_both_orders(self):
        for order in (("release", "debug"), ("debug", "release")):
            with tempfile.TemporaryDirectory(prefix="native root ") as directory:
                engine = ForgeEngine(ROOT / "zbuild.py")
                engine.root = Path(directory)
                root = engine.root / "installed"
                engine.config = replace(engine.config, install_root=root)
                for profile in order:
                    req = request("install", profile)
                    stage = engine.staging(req, "nng")
                    stage.mkdir(parents=True)
                    (stage / "lib.a").write_text(profile)
                    receipt = make_receipt(stage, "nng", profile, sources=[], conan=None,
                                           references=[], dependencies={})
                    write_json(stage / RECEIPT_NAME, receipt)
                    engine.execute(req, ("nng",))
                    engine.execute(req, ("nng",))
                    engine.execute(request("clean", profile), ("nng",))
                    self.assertFalse(stage.exists())
                    for installed in order[:order.index(profile) + 1]:
                        self.assertEqual((root / installed.title() / "lib.a").read_text(), installed)

    @unittest.skipUnless(shutil.which("cmake"), "requires CMake")
    def test_managed_package_rejects_fallback_and_conflicting_imports(self):
        with tempfile.TemporaryDirectory(prefix="cmake root ") as directory:
            root = Path(directory)
            deps = root / "Debug/lib/cmake/zeta_deps"
            deps.mkdir(parents=True)
            template = (ROOT / "cmake_util/ForgePackages.cmake.in").read_text()
            (deps / "ForgePackages.cmake").write_text(
                template.replace("@PROFILE@", "Debug").replace("@CONFIGS@", "")
                .replace("@TARGETS@", "fmt::fmt")
            )
            (root / "CMakeLists.txt").write_text("""
cmake_minimum_required(VERSION 3.20)
project(isolation NONE)
if(CONFLICT)
  add_library(fmt::fmt INTERFACE IMPORTED)
endif()
include("${CMAKE_CURRENT_SOURCE_DIR}/Debug/lib/cmake/zeta_deps/ForgePackages.cmake")
if(LATE)
  add_library(fmt::fmt STATIC IMPORTED)
  set_target_properties(fmt::fmt PROPERTIES IMPORTED_CONFIGURATIONS RELEASE
    IMPORTED_LOCATION_RELEASE "${CMAKE_CURRENT_SOURCE_DIR}/Release/lib/libfmt.a")
  set(fmt_FOUND TRUE)
endif()
forge_find_package(nng)
forge_check_import(nng::nng)
""")
            other = root / "Release/lib/cmake/nng"
            other.mkdir(parents=True)
            (other / "nngConfig.cmake").write_text('message(FATAL_ERROR "Wrong provider")')
            (root / "Release/lib/libnng.a").touch()
            (root / "Release/lib/libfmt.a").touch()
            current = deps.parent / "nng"

            def configure(*options):
                return subprocess.run(
                    ["cmake", "-S", root, "-B", root / "build", "-DCMAKE_BUILD_TYPE=Debug",
                     f"-Dnng_DIR={other}", f"-DCMAKE_PREFIX_PATH={root / 'Release'}", *options],
                    text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False,
                )

            self.assertIn("Missing nng", configure().stdout)
            current.mkdir()
            package = current / "nngConfig.cmake"
            for profile in ("Release", "Debug"):
                archive = root / profile / "lib/libnng.a"
                archive.touch()
                package.write_text(
                    'add_library(nng::nng STATIC IMPORTED)\n'
                    f'set_property(TARGET nng::nng PROPERTY IMPORTED_LOCATION_DEBUG "{archive}")\n'
                )
                result = configure()
                if profile == "Release":
                    self.assertIn("Invalid DEBUG import", result.stdout)
                else:
                    self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("Pre-existing fmt::fmt", configure("-DLATE=ON").stdout)
            self.assertIn("Pre-existing fmt::fmt", configure("-DCONFLICT=ON").stdout)
            self.assertIn("cannot serve", configure("-DCMAKE_BUILD_TYPE=Release").stdout)

    @unittest.skipUnless(shutil.which("cmake"), "requires CMake")
    def test_direct_core_import_before_forge_dependency(self):
        with tempfile.TemporaryDirectory(prefix="direct import ") as directory:
            root = Path(directory)
            prefix = root / "Debug"
            deps = prefix / "lib/cmake/zeta_deps"
            deps.mkdir(parents=True)
            (deps / "ForgePackages.cmake").write_text(package_helper(deps, "Debug"))
            (prefix / "lib/libzpp.a").touch()
            core = deps.parent / "zpp"
            core.mkdir()
            (core / "zppConfig.cmake").write_text("""
include("${CMAKE_CURRENT_LIST_DIR}/../zeta_deps/ForgePackages.cmake")
if(NOT TARGET zpp::zpp)
  add_library(zpp::zpp STATIC IMPORTED)
  set_property(TARGET zpp::zpp PROPERTY IMPORTED_LOCATION_DEBUG
               "${CMAKE_SOURCE_DIR}/Debug/lib/libzpp.a")
  if(FOREIGN_ORIGIN)
    set_property(TARGET zpp::zpp PROPERTY ZETA_FORGE_ORIGIN "other")
  endif()
endif()
forge_check_import(zpp::zpp)
""")
            (root / "CMakeLists.txt").write_text("""
cmake_minimum_required(VERSION 3.20)
project(direct_import NONE)
find_package(zpp CONFIG REQUIRED)
forge_find_package(zpp)
""")
            for origin in ("ON", "OFF"):
                with self.subTest(foreign_origin=origin):
                    result = subprocess.run(
                        ["cmake", "-S", root, "-B", root / origin, "-DCMAKE_BUILD_TYPE=Debug",
                         f"-Dzpp_DIR={core}", f"-DFOREIGN_ORIGIN={origin}"],
                        text=True, capture_output=True, check=False,
                    )
                    if origin == "ON":
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("Pre-existing zpp::zpp", result.stderr)
                    else:
                        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("cmake"), "requires CMake")
    def test_validate_conan_imports_across_repeated_package_lookups(self):
        with tempfile.TemporaryDirectory(prefix="external conan ") as directory:
            root = Path(directory)
            deps = root / "Debug/lib/cmake/zeta_deps"
            hpx = deps.parent / "HPX/forge-deps"
            deps.mkdir(parents=True)
            hpx.mkdir(parents=True)
            for folder, recipe in ((deps, "fmt"), (hpx, "jemalloc")):
                package = root / "cache" / recipe
                package.mkdir(parents=True)
                (package / "library.a").touch()
                (folder / f"{recipe}-debug-test-data.cmake").write_text(
                    f'set({recipe}_PACKAGE_FOLDER_DEBUG "{package}")\n'
                )
            (deps / "fmtTargets.cmake").write_text("add_library(fmt::fmt INTERFACE IMPORTED)\n")
            (deps / "sampleConfig.cmake").write_text("""
if(NOT TARGET fmt::fmt)
  include("${CMAKE_CURRENT_LIST_DIR}/fmtTargets.cmake")
  foreach(name fmt jemalloc)
    add_library(CONAN_LIB::${name}_lib_DEBUG STATIC IMPORTED)
    set_property(TARGET CONAN_LIB::${name}_lib_DEBUG PROPERTY IMPORTED_LOCATION_DEBUG
                 "${CMAKE_SOURCE_DIR}/cache/${name}/library.a")
  endforeach()
endif()
""")
            (deps / "ForgePackages.cmake").write_text(package_helper(deps, "Debug"))
            (root / "CMakeLists.txt").write_text("""
cmake_minimum_required(VERSION 3.21)
project(zeta_vault NONE)
include("${CMAKE_SOURCE_DIR}/Debug/lib/cmake/zeta_deps/ForgePackages.cmake")
forge_find_package(sample)
add_library(zeta_vault_c INTERFACE)
add_library(zeta_vault::c ALIAS zeta_vault_c)
if(MISMATCH STREQUAL "mapping")
  set_property(TARGET CONAN_LIB::fmt_lib_DEBUG PROPERTY MAP_IMPORTED_CONFIG_DEBUG RELEASE)
elseif(MISMATCH STREQUAL "location")
  set_property(TARGET CONAN_LIB::fmt_lib_DEBUG PROPERTY IMPORTED_LOCATION_DEBUG
               "${CMAKE_SOURCE_DIR}/cache/jemalloc/library.a")
endif()
add_subdirectory(child)
""")
            (root / "child").mkdir()
            (root / "child/CMakeLists.txt").write_text("forge_find_package(sample)\n")
            for variant, error in (("none", ""), ("location", "Unexpected DEBUG"), ("mapping", "Invalid DEBUG")):
                with self.subTest(variant=variant):
                    result = subprocess.run(
                        ["cmake", "-S", root, "-B", root / variant, "-DCMAKE_BUILD_TYPE=Debug",
                         f"-DMISMATCH={variant}"], text=True, capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode == 0, not error, result.stderr)
                    self.assertIn(error, result.stderr)

    def test_root_change_and_failed_configure_invalidate_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = replace(load_repo_config(ROOT / "zbuild.py"), install_root=root / "one")

            class Consumer(CMakeProjectBuilder):
                uses_conan = False
                source_dir = root
                configure_command = CMakeProjectBuilder.workspace_arguments

            builder = Consumer(script_path=root / "zbuild.py", repo_config=config,
                               args=CommonBuildArgs("Debug"))
            cache = builder.build_dir / "CMakeCache.txt"
            with patch("zeta_forge.cmake_builder.run_command") as cmake:
                builder.prepare()
                cache.write_text(f"CMAKE_INSTALL_PREFIX:PATH={root}/one/Debug\n")
                builder.repo_config = replace(config, install_root=root / "two")
                cmake.side_effect = RuntimeError("configure failed")
                with self.assertRaisesRegex(RuntimeError, "configure failed"):
                    builder.prepare()
                self.assertFalse(cache.exists())
                self.assertFalse(builder.configure_stamp.exists())
                cmake.side_effect = None
                builder.repo_config = config
                builder.prepare()
                self.assertEqual(cmake.call_count, 3)
