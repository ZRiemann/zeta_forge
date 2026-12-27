"""Side-effect bounded regression coverage for the public build contract."""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

FORGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FORGE / "common"))

from zeta_forge import build_cli, build_contract, build_log
from zeta_forge.build_cli import Product, Project, Request, cli
from zeta_forge.build_ops import remove_generated, run_program
from zeta_forge.cmake_builder import CommonBuildArgs
from zeta_forge.cmake_engine import CMakeEngine
from zeta_forge.config import load_repo_config
from zeta_forge.gradle_engine import GradleEngine
from zeta_forge.rust_engine import RustEngine, RustTarget


def request(action: str, profile: str = "release", **options) -> Request:
    return Request(action, profile, 2, argparse.Namespace(**options))


class ContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = mock.Mock()
        self.engine.describe.return_value = {"scope": "native"}
        self.project = Project(
            "sample",
            (
                Product("app", "native", "application", ("build", "run", "dev", "clean")),
                Product("lib", "native", "library", ("build", "clean")),
            ),
            {"native": self.engine},
            ("app", "lib"),
            run_default="app",
        )

    def invoke(self, *args: str) -> tuple[int, str]:
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            status = cli(self.project, args)
        return status, output.getvalue()

    def test_legacy_contract_imports_and_constructors(self) -> None:
        for name in ("Product", "Project", "Request", "Engine"):
            self.assertIs(getattr(build_cli, name), getattr(build_contract, name))
        self.assertIs(build_cli.log, build_log.log)
        options = argparse.Namespace(extension_value="retained")
        req = Request("build", "release", 2, options)
        self.assertIs(req.options, options)
        self.assertEqual(req.arguments, ())
        project = Project("sample", (), {}, ())
        self.assertIsNone(project.run_default)
        self.assertEqual(project.action_defaults, {})

        @dataclass(frozen=True)
        class ConsumerArgs(CommonBuildArgs):
            component: str

        args = ConsumerArgs("Release", "core", jobs=2, refresh_conan_lock=True)
        self.assertEqual((args.build_type, args.component, args.jobs, args.refresh_conan_lock),
                         ("Release", "core", 2, True))

    def test_engine_without_prepare_remains_compatible(self) -> None:
        engine = mock.Mock(spec=build_contract.Engine)
        engine.describe.return_value = {}
        self.project = Project(
            "legacy", (Product("app", "native", "app", ("build",)),),
            {"native": engine}, ("app",),
        )
        status, output = self.invoke("build")
        self.assertEqual(status, 0)
        self.assertIn("succeeded=1 failed=0", output)
        self.assertEqual(
            [call[0] for call in engine.method_calls],
            ["validate_request", "describe", "preflight", "execute"],
        )

    def test_defaults_profiles_and_deduplication(self) -> None:
        self.assertEqual(self.invoke("build")[0], 0)
        req, names = self.engine.execute.call_args.args
        self.assertEqual(names, ("app", "lib"))
        self.assertEqual(
            (req.profile, req.cmake_profile, req.cargo_profile), ("release", "Release", "release")
        )
        self.assertEqual(self.invoke("build", "lib", "lib", "--profile", "debug")[0], 0)
        req, names = self.engine.execute.call_args.args
        self.assertEqual(names, ("lib",))
        self.assertEqual((req.cmake_profile, req.cargo_profile), ("Debug", "dev"))

    def test_invalid_and_removed_syntax(self) -> None:
        for args in (
            ("--rebuild",),
            ("build", "--all"),
            ("build", "--subsystem", "app"),
            ("build", "--BUILD_TYPE=Release"),
            ("frontend", "build"),
            ("build", "--profile", "dev"),
            ("build", "unknown"),
            ("test", "lib"),
            ("run", "app", "lib"),
            ("build", "--", "secret"),
            ("build", "-j", "0"),
        ):
            with self.subTest(args=args):
                self.assertEqual(self.invoke(*args)[0], 2)
        self.engine.execute.assert_not_called()

    def test_read_only_modes_do_not_preflight_or_execute(self) -> None:
        for args in (("--help",), ("list",), ("metadata",), ("clean", "--dry-run")):
            self.assertEqual(self.invoke(*args)[0], 0)
        self.engine.execute.assert_not_called()
        self.engine.preflight.assert_not_called()
        self.engine.prepare.assert_not_called()

    def test_run_forwards_without_logging_arguments(self) -> None:
        status, output = self.invoke("run", "--", "--password", "test-secret")
        self.assertEqual(status, 0)
        self.assertNotIn("test-secret", output)
        self.assertEqual(
            self.engine.execute.call_args.args[0].arguments, ("--password", "test-secret")
        )

    def test_all_preflights_precede_any_execution(self) -> None:
        second = mock.Mock()
        second.describe.return_value = {}
        second.preflight.side_effect = RuntimeError("missing tool")
        self.project = Project(
            "two",
            self.project.products + (Product("other", "other", "other", ("build",)),),
            {"native": self.engine, "other": second},
            ("app", "other"),
        )
        self.assertEqual(self.invoke("build")[0], 1)
        self.engine.execute.assert_not_called()
        second.preflight.side_effect = None
        self.engine.execute.side_effect = RuntimeError("failed")
        self.assertEqual(self.invoke("build")[0], 1)
        second.execute.assert_not_called()
        self.engine.execute.side_effect = KeyboardInterrupt
        self.assertEqual(self.invoke("build")[0], 130)

    def test_all_preflights_and_preparations_precede_execution(self) -> None:
        second = mock.Mock()
        second.describe.return_value = {}
        self.project = Project(
            "two",
            (
                Product("app", "native", "application", ("rebuild",)),
                Product("other", "other", "other", ("rebuild",)),
            ),
            {"native": self.engine, "other": second},
            ("app", "other"),
        )
        order: list[str] = []
        self.engine.preflight.side_effect = lambda *_: order.append("native preflight")
        second.preflight.side_effect = lambda *_: order.append("other preflight")
        self.engine.prepare.side_effect = lambda *_: order.append("native prepare")
        second.prepare.side_effect = lambda *_: order.append("other prepare")
        self.engine.execute.side_effect = lambda *_: order.append("native execute")
        second.execute.side_effect = lambda *_: order.append("other execute")
        self.assertEqual(self.invoke("rebuild")[0], 0)
        self.assertEqual(
            order,
            [
                "native preflight", "other preflight", "native prepare",
                "other prepare", "native execute", "other execute",
            ],
        )
        order.clear()
        second.prepare.side_effect = RuntimeError("tool installation failed")
        self.assertEqual(self.invoke("rebuild")[0], 1)
        self.assertEqual(order, ["native preflight", "other preflight", "native prepare"])
        self.engine.execute.assert_called_once()
        second.execute.assert_called_once()

    def test_later_preflight_failure_never_acquires_rust_source_patch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rust = RustEngine(
                root, mock.Mock(), {"crate": RustTarget("crate", root)}, root / "target",
            )
            manager = mock.Mock()
            marker = root / "patch-acquired"
            second = mock.Mock()
            second.describe.return_value = {}
            actions = ("fetch", "rebuild")
            project = Project(
                "two",
                (Product("crate", "rust", "crate", actions),
                 Product("other", "other", "other", actions)),
                {"rust": rust, "other": second},
                ("crate", "other"),
            )

            def reject_preflight(*args: object) -> None:
                self.assertFalse(marker.exists())
                raise RuntimeError("later engine preflight failed")

            second.preflight.side_effect = reject_preflight
            with (
                mock.patch.object(rust, "manager", return_value=manager),
                mock.patch.object(rust, "prepare") as prepare,
                mock.patch.object(rust, "execute") as execute,
                mock.patch("zeta_forge.rust_patches.prepare_patches",
                           side_effect=lambda *_: marker.touch()) as acquire,
            ):
                self.project = project
                for action in actions:
                    with self.subTest(action=action):
                        status, output = self.invoke(action)
                        self.assertEqual(status, 1)
                        self.assertIn("later engine preflight failed", output)
                acquire.assert_not_called()
                prepare.assert_not_called()
                execute.assert_not_called()
            second.execute.assert_not_called()
            self.assertFalse(marker.exists())

    def test_failed_rust_preparation_preserves_rebuild_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rust = RustEngine(
                root, mock.Mock(), {"crate": RustTarget("crate", root)}, root / "target",
            )
            existing = rust.artifact(request("build"), "crate")
            existing.parent.mkdir(parents=True)
            existing.write_bytes(b"existing")
            manager = mock.Mock()
            manager.project.source_patches = ()
            self.project = Project(
                "fixture", (Product("crate", "rust", "crate", ("rebuild",)),),
                {"rust": rust}, ("crate",),
            )
            with (
                mock.patch.object(rust, "manager", return_value=manager) as create,
                mock.patch.object(rust, "environment", side_effect=RuntimeError("prepared state drift")),
                mock.patch.object(rust, "build") as build,
            ):
                status, output = self.invoke("rebuild")
                self.assertEqual(status, 1)
                self.assertIn("prepared state drift", output)
                create.assert_called_once()
                build.assert_not_called()
            self.assertEqual(existing.read_bytes(), b"existing")

    def test_missing_desktop_libxdo_fails_before_rebuild_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rust = RustEngine(
                root, mock.Mock(), {"app": RustTarget("app", root, "dioxus", ("desktop",))}, root / "target",
            )
            existing = rust.artifact(request("build"), "app")
            existing.parent.mkdir(parents=True)
            existing.write_bytes(b"existing")
            manager = mock.Mock()
            manager.project.capabilities = ("dioxus-desktop",)
            self.project = Project(
                "fixture", (Product("app", "rust", "app", ("rebuild",)),),
                {"rust": rust}, ("app",),
            )
            with (
                mock.patch.object(rust, "manager", return_value=manager),
                mock.patch.object(rust, "prepare") as prepare,
                mock.patch("zeta_forge.rust_engine.sys.platform", "linux"),
                mock.patch("zeta_forge.rust_engine.require_command", side_effect=lambda name: name),
                mock.patch("zeta_forge.rust_engine.run_command", side_effect=[
                    subprocess.CompletedProcess([], 0),
                    subprocess.CompletedProcess([], 1, "", "cannot find -lxdo"),
                ]) as run,
            ):
                status, output = self.invoke("rebuild")
            self.assertEqual(status, 1)
            self.assertIn("Install libxdo-dev", output)
            self.assertEqual(run.call_args.args[0][-1], "-lxdo")
            prepare.assert_not_called()
            self.assertEqual(existing.read_bytes(), b"existing")


class AdapterTests(unittest.TestCase):
    def test_registered_rust_deliveries_use_existing_cli_and_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager = mock.Mock()
            manager.project.source_patches = ()
            manager.project.native_dependencies = ()
            manager.project.capabilities = ("dioxus-web-fullstack",)
            manager.project.catalog.capabilities = {
                "dioxus-web-fullstack": {"cargo-tool": "dioxus-cli"},
            }
            manager.project.workspace_dir = root
            manager.cargo_command.side_effect = lambda *args: ["cargo", *args]
            manager.require_cargo_tool.return_value = "/fixture/dx"
            targets = {
                "library": RustTarget("fixture-lib", root, features=("fixture",)),
                "site": RustTarget("fixture-site", root, "fullstack", ("web",)),
            }
            engine = RustEngine(root, mock.Mock(), targets, root / "target")
            project = Project(
                "fixture", tuple(Product(name, "rust", name, ("build",)) for name in targets),
                {"rust": engine}, tuple(targets),
            )
            with (
                mock.patch.object(engine, "manager", return_value=manager) as load,
                mock.patch.object(engine, "environment", return_value={}),
                mock.patch("zeta_forge.rust_engine.run_command") as run,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cli(project, ["build"]), 0)
                load.assert_called_once()
            commands = [call.args[0] for call in run.call_args_list]
            self.assertEqual(commands, [
                ["cargo", "build", "--locked", "--profile", "release",
                 "-p", "fixture-lib", "--features", "fixture"],
                ["/fixture/dx", "build", "--locked", "--package", "fixture-site",
                 "--web", "--release", "--fullstack", "true", "--force-sequential", "true"],
            ])

    def test_cmake_selected_targets_tests_and_components(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            builder = mock.Mock(build_dir=root / "build/Release", source_dir=root)
            builder.repo_config.env = {}
            engine = CMakeEngine(
                root,
                lambda req, names: builder,
                ("app", "lib"),
                test_targets=lambda names: ("unit_tests",),
                components={"lib": ("library",)},
            )
            engine.execute(request("build"), ("app",))
            builder.build.assert_called_once_with(("app",), jobs=2)
            with mock.patch("zeta_forge.cmake_engine.run_command") as run:
                engine.execute(request("test"), ("lib",))
            builder.build.assert_called_with(("unit_tests",), jobs=2)
            self.assertIn("--no-tests=error", run.call_args.args[0])
            builder.layout.prefix = root / "Release"
            with mock.patch("zeta_forge.cmake_engine.install_components") as install:
                engine.execute(request("install"), ("lib",))
            install.assert_called_once_with(builder, ("library",), root / "Release")

    def test_cargo_profile_features_and_fullstack(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = RustEngine(
                root,
                mock.Mock(),
                {"app": RustTarget("app", root, "fullstack", ("web",))},
                root / "target",
            )
            manager = mock.Mock()
            manager.require_cargo_tool.return_value = "/managed/bin/dx"
            with (
                mock.patch.object(engine, "environment", return_value={}),
                mock.patch("zeta_forge.rust_engine.run_command") as run,
            ):
                engine.build(manager, request("build"), ("app",))
            command = run.call_args.args[0]
            for flag in ("--locked", "--release", "--web", "--fullstack", "--force-sequential"):
                self.assertIn(flag, command)
            self.assertNotIn("--debug-symbols", command)
            with mock.patch.object(engine, "cargo") as cargo:
                engine.validate_code(manager, request("check", "debug"), ("app",))
            commands = [call.args[2:] for call in cargo.call_args_list]
            self.assertEqual(commands[0], ("fmt", "--all", "--", "--check"))
            self.assertEqual(len(commands), 5)
            self.assertTrue(any("server" in cmd for cmd in commands))
            self.assertTrue(any("wasm32-unknown-unknown" in cmd for cmd in commands))
            for cmd in commands[1:]:
                self.assertIn("--locked", cmd)
                self.assertEqual(cmd[cmd.index("--profile") + 1], "dev")
            with mock.patch.object(engine, "cargo") as cargo:
                engine.validate_code(manager, request("test"), ("app",))
            self.assertEqual(cargo.call_count, 1)
            self.assertNotIn("wasm32-unknown-unknown", cargo.call_args.args)

    def test_cargo_library_artifact_and_features(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = RustEngine(
                root, mock.Mock(),
                {"lib": RustTarget("zust", root, artifact_name="libz.rlib", features=("log",)),
                 "app": RustTarget("app", root)},
                root / "target",
            )
            engine.validate_request(request("check"), ("lib", "app"))
            self.assertEqual(engine.artifact(request("build"), "lib"), root / "target/release/libz.rlib")
            self.assertEqual(engine.artifact(request("build", "debug"), "app"), root / "target/debug/app")
            manager = mock.Mock()
            with mock.patch.object(engine, "cargo") as cargo:
                engine.build(manager, request("build"), ("lib", "app"))
                commands = [call.args[2:] for call in cargo.call_args_list]
                self.assertEqual(commands[0][-2:], ("--features", "log"))
                self.assertNotIn("--features", commands[1])
            for action in ("check", "test"):
                with mock.patch.object(engine, "cargo") as cargo:
                    engine.validate_code(manager, request(action), ("lib",))
                for call in cargo.call_args_list:
                    command = call.args[2:]
                    if command[0] != "fmt":
                        self.assertEqual(command[command.index("--features") + 1], "log")
                        self.assertIn("--locked", command)
            description = engine.describe(request("build"), ("lib",))
            self.assertEqual(description["features"], {"lib": ["log"]})
            for filename in ("", "..", "../bad", "/tmp/bad", "bad\\path"):
                engine.targets = {"lib": RustTarget("zust", root, artifact_name=filename)}
                with self.assertRaisesRegex(ValueError, "single output filename"):
                    engine.validate_request(request("build"), ("lib",))
            engine.targets = {"lib": RustTarget("app", root, "fullstack", features=("log",))}
            with self.assertRaisesRegex(ValueError, "plain Cargo"):
                engine.validate_request(request("build"), ("lib",))

    def test_dioxus_web_release_can_disable_debug_symbols(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = RustEngine(
                root,
                mock.Mock(),
                {
                    "app": RustTarget(
                        "app", root, "fullstack", ("web",), web_release_debug_symbols=False
                    )
                },
                root / "target",
            )
            manager = mock.Mock()
            manager.require_cargo_tool.return_value = "/managed/bin/dx"
            with (
                mock.patch.object(engine, "environment", return_value={}),
                mock.patch("zeta_forge.rust_engine.run_command") as run,
            ):
                engine.build(manager, request("build"), ("app",))
                release_command = run.call_args.args[0]
                engine.build(manager, request("build", "debug"), ("app",))
                debug_command = run.call_args.args[0]
            self.assertEqual(
                release_command[release_command.index("--debug-symbols") + 1], "false"
            )
            self.assertNotIn("--debug-symbols", debug_command)

    def test_cargo_example_selectors_features_and_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = RustEngine(
                root, mock.Mock(),
                {"logging": RustTarget("zust", root, features=("log",), example="logging")},
                root / "build/cargo",
            )
            manager = mock.Mock()
            for profile, cargo_profile in (("debug", "dev"), ("release", "release")):
                with self.subTest(profile=profile), mock.patch.object(engine, "cargo") as cargo:
                    engine.build(manager, request("build", profile), ("logging",))
                    engine.validate_code(manager, request("check", profile), ("logging",))
                    engine.validate_code(manager, request("test", profile), ("logging",))
                    commands = [call.args[2:] for call in cargo.call_args_list]
                    self.assertEqual(
                        [cmd[0] for cmd in commands], ["build", "fmt", "check", "clippy", "test"]
                    )
                    for command in commands:
                        if command[0] == "fmt":
                            continue
                        self.assertIn("--locked", command)
                        self.assertNotIn("--all-targets", command)
                        for flag, value in (
                            ("--example", "logging"), ("--features", "log"),
                            ("-p", "zust"), ("--profile", cargo_profile),
                        ):
                            self.assertEqual(command[command.index(flag) + 1], value)
                    with mock.patch("zeta_forge.rust_engine.sys.platform", "linux"):
                        self.assertEqual(
                            engine.artifact(request("build", profile), "logging"),
                            root / "build/cargo" / profile / "examples/logging",
                        )
                    with mock.patch("zeta_forge.rust_engine.sys.platform", "win32"):
                        self.assertEqual(
                            engine.artifact(request("build", profile), "logging"),
                            root / "build/cargo" / profile / "examples/logging.exe",
                        )
            description = engine.describe(request("build"), ("logging",))
            self.assertEqual(description["examples"], {"logging": "logging"})
            self.assertEqual(description["features"], {"logging": ["log"]})
            self.assertEqual(description["run_directories"], {"logging": str(root)})

    def test_cargo_example_rejects_invalid_names_and_conflicts(self) -> None:
        root = Path("/project")
        for example in (
            "", " ", ".", "..", "../logging", "examples/logging", "/logging", "a\\b", "C:logging",
        ):
            engine = RustEngine(
                root, mock.Mock(), {"example": RustTarget("app", root, example=example)},
                root / "build",
            )
            with self.subTest(example=example), self.assertRaisesRegex(ValueError, "not a path"):
                engine.validate_request(request("build"), ("example",))
        for options in (
            {"artifact_name": "app"}, {"artifact_name": ""},
            {"kind": "fullstack"}, {"platforms": ("desktop",)},
        ):
            engine = RustEngine(
                root, mock.Mock(),
                {"example": RustTarget("app", root, example="logging", **options)}, root / "build",
            )
            with self.subTest(options=options), self.assertRaisesRegex(
                ValueError, "plain Cargo target without artifact_name"
            ):
                engine.validate_request(request("build"), ("example",))

    def test_cargo_example_run_and_dev_preserve_arguments_and_working_directory(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = RustEngine(
                root, mock.Mock(), {"logging": RustTarget("zust", root, example="logging")},
                root / "build/cargo",
            )
            manager = mock.Mock()
            manager.project.native_dependencies = ()
            order: list[str] = []
            with (
                mock.patch.object(engine, "manager", return_value=manager),
                mock.patch.object(engine, "environment", return_value={}),
                mock.patch.object(
                    engine, "build", side_effect=lambda *_: order.append("build")
                ) as build,
                mock.patch(
                    "zeta_forge.run_spec.run_program",
                    side_effect=lambda *a, **kw: order.append("run"),
                ) as run,
            ):
                with self.assertRaisesRegex(RuntimeError, "built artifact is missing"):
                    engine.preflight(request("run"), ("logging",))
                build.assert_not_called()
                run.assert_not_called()
                artifact = engine.artifact(request("run"), "logging")
                artifact.parent.mkdir(parents=True)
                artifact.touch()
                engine.preflight(request("run"), ("logging",))
                manager.doctor.assert_not_called()
                for action, expected in (("run", ["run"]), ("dev", ["build", "run"])):
                    order.clear()
                    req = Request(
                        action, "release", 2, argparse.Namespace(),
                        ("doc/config with spaces.json", "example", "--token=secret"),
                    )
                    engine.execute(req, ("logging",))
                    self.assertEqual(order, expected)
                    self.assertEqual(run.call_args.args[0], [artifact, *req.arguments])
                    self.assertEqual(run.call_args.kwargs["cwd"], root)
                run.reset_mock()
                build.side_effect = RuntimeError("build failed")
                with self.assertRaisesRegex(RuntimeError, "build failed"):
                    engine.execute(request("dev"), ("logging",))
                run.assert_not_called()

    def test_cargo_example_cleanup_shares_profile_and_rebuilds_only_selection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = RustEngine(root, mock.Mock(), {
                "lib": RustTarget("zust", root, artifact_name="libz.rlib"),
                "app": RustTarget("app", root),
                "logging": RustTarget("zust", root, example="logging"),
            }, root / "build/cargo")
            for profile in ("debug", "release"):
                for name in engine.targets:
                    artifact = engine.artifact(request("build", profile), name)
                    artifact.parent.mkdir(parents=True, exist_ok=True)
                    artifact.touch()
            req = request("rebuild", "debug")
            description = engine.describe(req, ("logging",))
            self.assertEqual(description["affected"], ["lib", "app", "logging"])
            self.assertEqual(
                description["affected_artifacts"]["logging"],
                str(root / "build/cargo/debug/examples/logging"),
            )
            with (
                mock.patch.object(engine, "manager"),
                mock.patch.object(engine, "environment", return_value={}),
                mock.patch.object(engine, "build") as build,
            ):
                engine.execute(req, ("logging",))
                self.assertEqual(build.call_args.args[2], ("logging",))
            for name in engine.targets:
                self.assertFalse(engine.artifact(req, name).exists())
                self.assertTrue(engine.artifact(request("build"), name).is_file())

    def test_dioxus_target_requires_matching_capability(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = RustEngine(
                root,
                mock.Mock(),
                {"app": RustTarget("app", root, "fullstack", ("web",))},
                root / "target",
            )
            manager = mock.Mock()
            manager.project.source_patches = ()
            manager.project.capabilities = ()
            with (
                mock.patch.object(engine, "manager", return_value=manager),
                mock.patch.object(engine, "environment", return_value={}),
            ):
                with self.assertRaisesRegex(RuntimeError, "requires capability"):
                    engine.preflight(request("doctor"), ("app",))
                manager.project.capabilities = ("dioxus-web-fullstack",)
                engine.preflight(request("doctor"), ("app",))
                manager.doctor.assert_called_once_with(
                    build_type="Release", capabilities={"dioxus-web-fullstack"}, check_cargo_tools=True
                )
                manager.doctor.reset_mock()
                engine.preflight(request("rebuild"), ("app",))
                manager.doctor.assert_called_once_with(
                    build_type="Release", capabilities={"dioxus-web-fullstack"}, check_cargo_tools=False, pending_source=True,
                )
                manager.project.catalog.capabilities = {
                    "dioxus-web-fullstack": {"cargo-tool": "dioxus-cli"}
                }
                engine.prepare(request("rebuild"), ("app",))
                manager.ensure_cargo_tool.assert_called_once_with("dioxus-cli")

    def test_rebuild_checks_the_selected_rust_capabilities(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manager = mock.Mock()
            manager.project.capabilities = ("dioxus-desktop", "dioxus-web-fullstack")
            engine = RustEngine(root, mock.Mock(), {
                "app": RustTarget("app", root, "dioxus", ("desktop", "web")),
                "site": RustTarget("site", root, "fullstack", ("web",)),
                "library": RustTarget("library", root),
            }, root / "target")
            for names, platform, expected in (
                (("app",), None, {"dioxus-desktop"}),
                (("app",), "web", {"dioxus-web-fullstack"}),
                (("app", "site"), None, {"dioxus-desktop", "dioxus-web-fullstack"}),
                (("library",), None, set()),
            ):
                with (
                    self.subTest(names=names, platform=platform),
                    mock.patch.object(engine, "manager", return_value=manager),
                    mock.patch("zeta_forge.rust_engine.sys.platform", "linux"),
                    mock.patch("zeta_forge.rust_engine.check_linux_dioxus_desktop") as check_desktop,
                ):
                    engine.preflight(request("rebuild", platform=platform), names)
                    manager.doctor.assert_called_once_with(
                        build_type="Release", capabilities=expected, check_cargo_tools=False, pending_source=True,
                    )
                    self.assertEqual(check_desktop.call_count, int("dioxus-desktop" in expected))
                    manager.doctor.reset_mock()

    def test_run_never_builds_and_preserves_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = RustEngine(
                root, mock.Mock(), {"app": RustTarget("app", root)}, root / "target"
            )
            with mock.patch.object(engine, "manager") as manager, mock.patch.object(engine, "build") as build:
                manager.return_value.project.native_dependencies = ()
                with self.assertRaisesRegex(RuntimeError, "missing"):
                    engine.preflight(request("run"), ("app",))
                with (
                    mock.patch.object(engine, "environment", return_value={}),
                    mock.patch("zeta_forge.run_spec.run_program") as run,
                ):
                    engine.execute(request("run"), ("app",))
                build.assert_not_called()
                self.assertEqual(run.call_args.kwargs["cwd"], root / "target/release")

    def test_profile_clean_protects_data_installs_and_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = RustEngine(
                root, mock.Mock(), {"app": RustTarget("app", root)}, root / "target"
            )
            for name in (
                "target/debug",
                "target/release",
                "target/dx/app/debug",
                "target/x86_64-unknown-linux-gnu/server-dev",
                "target/wasm32-unknown-unknown/wasm-dev",
                "target/wasm32-unknown-unknown/wasm-release",
                "data",
                "install",
            ):
                (root / name).mkdir(parents=True)
                (root / name / "sentinel").touch()
            engine.clean(request("clean", "debug"))
            self.assertFalse((root / "target/debug").exists())
            for name in (
                "target/release",
                "target/wasm32-unknown-unknown/wasm-release",
                "data",
                "install",
            ):
                self.assertTrue((root / name / "sentinel").is_file())
            self.assertFalse((root / "target/x86_64-unknown-linux-gnu/server-dev").exists())
            self.assertFalse((root / "target/wasm32-unknown-unknown/wasm-dev").exists())
            with self.assertRaises(RuntimeError):
                remove_generated(root, root)
            (root / "link").symlink_to(root / "install", target_is_directory=True)
            with self.assertRaises(RuntimeError):
                remove_generated(root / "link", root)

    def test_gradle_variants_and_apk_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = GradleEngine(root, root / "android", environment=lambda req: {})
            for variant in ("debug", "release"):
                apk = root / "android/app/build/outputs/apk" / variant / "app.apk"
                apk.parent.mkdir(parents=True)
                apk.write_bytes(variant.encode())
            engine.clean(request("clean", "debug"))
            self.assertEqual(
                (root / "android/app/build/outputs/apk/release/app.apk").read_bytes(), b"release"
            )
            self.assertFalse((root / "android/app/build/outputs/apk/debug").exists())
            toolchain = {"JAVA_HOME": "/test/jdk", "ANDROID_HOME": "/test/sdk", "ANDROID_SDK_ROOT": "/test/sdk"}
            with (
                mock.patch("zeta_forge.gradle_engine.require_android_environment", return_value=toolchain),
                mock.patch("zeta_forge.gradle_engine.run_command") as run,
            ):
                engine.execute(request("test", "debug"), ("android",))
                self.assertIn(":app:testDebugUnitTest", run.call_args.args[0])
                self.assertIn("-Pandroid.builder.sdkDownload=false", run.call_args.args[0])
                self.assertIn("-Dorg.gradle.java.home=/test/jdk", run.call_args.args[0])
                self.assertEqual(run.call_args.kwargs["env"], toolchain)
                engine.execute(request("build"), ("android",))
                self.assertIn(":app:assembleRelease", run.call_args.args[0])

    def test_foreground_process_arguments_and_interrupt(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            run_program(
                [sys.executable, "-c", "import sys; assert sys.argv[1] == 'secret'", "secret"],
                cwd=FORGE,
                env=dict(os.environ),
            )
        self.assertNotIn("secret", output.getvalue())
        process = mock.Mock(pid=9876)
        process.wait.side_effect = [KeyboardInterrupt, 0]
        with (
            mock.patch("zeta_forge.process.subprocess.Popen", return_value=process),
            mock.patch("zeta_forge.process.os.killpg") as kill,
        ):
            with self.assertRaises(KeyboardInterrupt):
                run_program([sys.executable], cwd=FORGE, env={})
        self.assertEqual(kill.call_count, 2)


class ForgeEntrypointTests(unittest.TestCase):
    def test_config_precedence_is_independent_of_sibling_contents(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            forge = workspace / "zeta_forge"
            (forge / "common/zeta_forge").mkdir(parents=True)
            (forge / "common/zeta_forge/config.py").touch()
            (forge / "builder").mkdir()
            (forge / "3rd").mkdir()
            project = root / "application"
            project.mkdir()
            environment = {
                "HOME": str(root),
                "ZETAX_ROOT": str(workspace),
                "ZETA_3RD_DIR": "$HOME/sources",
                "ZETA_GRPC_SRC_DIR": "$HOME/custom-grpc",
                "ZETA_INSTALL_ROOT": "~/.fixture",
                "ZETA_CXX_STANDARD": "23",
                "ZETA_APP_SRC_DIR": "",
            }
            with mock.patch.dict(os.environ, environment, clear=True):
                config = load_repo_config(
                    project / "zbuild.py",
                    project_source_defaults={"ZETA_APP_SRC_DIR": project / "src"},
                )
            self.assertEqual(config.forge_root, forge)
            self.assertEqual(config.install_root, root / ".fixture")
            self.assertEqual(config.cxx_standard, "23")
            self.assertEqual(config.source_dir("ZETA_GRPC_SRC_DIR"), root / "custom-grpc")
            self.assertEqual(config.source_dir("ZETA_NNG_SRC_DIR"), root / "sources/nng")
            self.assertEqual(config.source_dir("ZETA_APP_SRC_DIR"), project / "src")
            self.assertFalse(config.install_root.exists())

    def test_launcher_is_read_only_and_rejects_legacy_flags(self) -> None:
        for args, expected in (
            (("--help",), 0),
            (("list",), 0),
            (("build", "--dry-run"), 0),
            (("test", "--profile", "debug", "--dry-run"), 0),
            (("build", "--all"), 2),
            (("build", "--BUILD_TYPE=Release"), 2),
        ):
            with self.subTest(args=args):
                result = subprocess.run(
                    [sys.executable, str(FORGE / "zbuild.py"), *args],
                    cwd=FORGE,
                    env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
