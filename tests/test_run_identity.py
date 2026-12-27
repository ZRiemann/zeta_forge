"""A configure or a sibling build cannot certify an old executable."""

from __future__ import annotations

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
sys.path.insert(0, str(ROOT / "common"))

from zeta_forge.build_contract import Request
from zeta_forge.cmake_engine import CMakeEngine
from zeta_forge.cmake_run import CMakeRunTarget
from zeta_forge.config import load_repo_config
from zeta_forge.native_artifacts import RECEIPT_NAME, make_receipt
from zeta_forge.native_publish import publish
from zeta_forge.rust_engine import RustEngine, RustTarget
from zeta_forge.state_io import write_json


class RunIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="native run ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.run_request = Request("run", "debug", 1, None)
        self.names = ("first", "second")

    def stale(self, engine, name="second") -> None:
        with self.assertRaisesRegex((ValueError, RuntimeError), "(?i)rebuild"):
            engine.preflight(self.run_request, (name,))
        with self.assertRaisesRegex((ValueError, RuntimeError), "(?i)rebuild"):
            engine.resolve_run(self.run_request, name)

    @unittest.skipUnless(all(shutil.which(tool) for tool in ("cmake", "ninja", "cc")), "CMake C fixture")
    def test_cmake_run_is_bound_to_the_built_target(self) -> None:
        build = self.root / "build"
        builder = SimpleNamespace(source_dir=self.root, build_dir=build)
        engine = CMakeEngine(
            self.root, lambda request, names: builder, self.names, test_targets=lambda names: (),
            run_targets={name: CMakeRunTarget(name) for name in self.names},
        )
        (self.root / "CMakeLists.txt").write_text(f"""
cmake_minimum_required(VERSION 3.20)
project(run_identity C)
include("{ROOT}/cmake_util/add_run_target.cmake")
foreach(name first second)
  add_executable(${{name}} ${{name}}.c)
  target_compile_definitions(${{name}} PRIVATE PREFIX="${{CMAKE_INSTALL_PREFIX}}")
  add_run_target(${{name}})
endforeach()
""")
        code = '#include <stdio.h>\nint main(void) { return puts(PREFIX) < 0; }\n'
        for name in self.names:
            (self.root / f"{name}.c").write_text(code)

        def configure(root: str) -> None:
            builder.install_prefix = self.root / root / "Debug"
            subprocess.run(["cmake", "-G", "Ninja", "-S", self.root, "-B", build, "-DCMAKE_BUILD_TYPE=Debug",
                            f"-DCMAKE_INSTALL_PREFIX={builder.install_prefix}"], check=True, capture_output=True)

        def compile_target(*names, success=True):
            result = subprocess.run(["cmake", "--build", build, "--target", *names], capture_output=True, check=False)
            self.assertEqual(result.returncode == 0, success, result.stdout)

        configure("A")
        self.assertIn("second", engine.describe(replace(self.run_request, action="metadata"), self.names)["executables"])
        compile_target(*self.names)
        engine.preflight(self.run_request, ("second",))
        configure("B")
        compile_target("first")
        engine.preflight(self.run_request, ("first",))
        self.stale(engine)
        (self.root / "second.c").write_text("#error fail\n")
        compile_target("second", success=False)
        self.stale(engine)
        (self.root / "second.c").write_text(code)
        compile_target("second")
        spec = engine.resolve_run(self.run_request, "second")
        self.assertEqual(subprocess.check_output([spec.executable], text=True).strip(), str(builder.install_prefix))
        self.publish_nng(self.root / "B", b"first")
        self.stale(engine)
        compile_target("second")
        engine.preflight(self.run_request, ("second",))
        self.publish_nng(self.root / "B", b"updated")
        self.stale(engine)
        compile_target("second")
        engine.preflight(self.run_request, ("second",))
        spec.executable.write_bytes(b"other")
        self.stale(engine)

    def publish_nng(self, root: Path, data: bytes) -> None:
        stage = root / "stage"
        for name in ("include/nng/nng.h", "lib/libnng.a"):
            path = stage / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        write_json(stage / RECEIPT_NAME, make_receipt(
            stage, "nng", "debug", sources=[], conan=None, references=[], dependencies={},
        ))
        publish(root / "Debug", root, (("nng", "debug", stage),))

    def test_rust_run_checks_native_libraries_and_executable(self) -> None:
        config = replace(load_repo_config(ROOT / "zbuild.py"), install_root=self.root / "A", env={})
        self.publish_nng(config.install_root, b"A")
        self.publish_nng(self.root / "B", b"B")
        project = SimpleNamespace(
            native_dependencies=("nng",), source_patches=(), toolchain_spec={"channel": "stable"},
            workspace_dir=self.root,
        )
        manager = SimpleNamespace(
            project=project, repo_config=config, validate=lambda: None, cargo_command=lambda *args: ["cargo", *args],
        )
        engine = RustEngine(self.root, config, {name: RustTarget(name, self.root) for name in self.names},
                            self.root / "target")
        build = replace(self.run_request, action="build")

        def compile_target(command, *, cwd, env):
            artifact = engine.artifact(build, command[-1])
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_text(env["RUSTFLAGS"])

        with (mock.patch.object(engine, "manager", return_value=manager),
              mock.patch("zeta_forge.rust_engine.run_command", side_effect=compile_target) as cargo):
            engine.build(manager, build, self.names)
            engine.preflight(self.run_request, ("second",))
            manager.repo_config = replace(config, install_root=self.root / "B")
            engine.config = manager.repo_config
            engine.build(manager, build, ("first",))
            self.stale(engine)
            engine.build(manager, build, ("second",))
            engine.preflight(self.run_request, ("second",))
            self.publish_nng(self.root / "B", b"updated")
            self.stale(engine)
            engine.build(manager, build, ("second",))
            engine.resolve_run(self.run_request, "second").executable.write_bytes(b"modified")
            self.stale(engine)
            engine.build(manager, build, ("second",))
            engine.preflight(self.run_request, ("second",))
            cargo.side_effect = RuntimeError("failed")
            with self.assertRaisesRegex(RuntimeError, "failed"):
                engine.build(manager, build, ("second",))
            self.stale(engine)
