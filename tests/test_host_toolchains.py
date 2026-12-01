from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "common"))

from zeta_forge import host_toolchains, rust_commands


class RustupDiscoveryTest(unittest.TestCase):
    def test_rustup_is_found_in_cargo_home_without_a_shell_path_reload(self) -> None:
        project = SimpleNamespace(toolchain_spec={"channel": "1.97.1"})
        with tempfile.TemporaryDirectory() as directory:
            cargo_home = Path(directory) / "cargo"
            rustup = cargo_home / "bin/rustup"
            rustup.parent.mkdir(parents=True)
            rustup.touch(mode=0o755)
            with mock.patch.dict(os.environ, {"PATH": directory, "CARGO_HOME": str(cargo_home)}):
                self.assertEqual(host_toolchains.ensure_rustup(), rustup)
                self.assertEqual(
                    rust_commands.rustup_command(project, "cargo", "--version"),
                    [rustup, "run", "1.97.1", "cargo", "--version"],
                )


class RustPreparationTest(unittest.TestCase):
    channel = "1.97.1"
    rustup = Path("/fixture/rustup")
    target = "wasm32-unknown-unknown"
    minimal = ("cargo", "rust-std", "rustc")
    required = (*minimal, "rustfmt", "clippy")

    def setUp(self) -> None:
        spec = {
            "channel": self.channel,
            "profile": "minimal",
            "components": ["rustfmt", "clippy"],
        }
        self.project = SimpleNamespace(
            toolchain_spec=spec,
            toolchain=Path("rust-toolchain.toml"),
            capabilities=("wasm",),
            catalog=SimpleNamespace(
                capabilities={"wasm": {"rust-targets": [self.target]}}
            ),
        )
        self.enterContext(
            mock.patch.object(
                host_toolchains, "load_rust_project", return_value=self.project
            )
        )
        self.enterContext(
            mock.patch.object(
                host_toolchains, "read_project_toml", return_value={"toolchain": spec}
            )
        )
        self.enterContext(
            mock.patch.object(
                host_toolchains, "ensure_rustup", return_value=self.rustup
            )
        )
        self.run_rustup = self.enterContext(mock.patch.object(subprocess, "run"))

    def components(self, names: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            [], 0, "\n".join(f"{name}-x86_64-unknown-linux-gnu" for name in names), ""
        )

    def prepare(self) -> None:
        host_toolchains.ensure_rust_toolchain(Path("forge"), Path("consumer"))

    def commands(self) -> list[list[object]]:
        return [call.args[0][1:] for call in self.run_rustup.call_args_list]

    def test_install_pins_components_and_targets_without_changing_default(self) -> None:
        success = subprocess.CompletedProcess([], 0, "", "")
        self.run_rustup.side_effect = [
            subprocess.CompletedProcess([], 1, "", "toolchain is not installed"),
            success,
            self.components(self.required),
            subprocess.CompletedProcess([], 0, self.target + "\n", ""),
            success,
            success,
        ]
        self.prepare()
        self.assertEqual(
            self.commands()[1],
            [
                "toolchain",
                "install",
                self.channel,
                "--profile",
                "minimal",
                "--no-self-update",
                "--no-update",
                "--component",
                "rustfmt",
                "--component",
                "clippy",
                "--target",
                self.target,
            ],
        )
        self.assertEqual(
            self.commands()[-2:],
            [
                ["run", self.channel, "rustc", "--version"],
                ["run", self.channel, "cargo", "--version"],
            ],
        )

    def test_repairs_existing_minimal_zeta_cat_toolchain(self) -> None:
        self.project.capabilities = ()
        success = subprocess.CompletedProcess([], 0, "", "")
        self.run_rustup.side_effect = [
            self.components(self.minimal),
            success,
            self.components(self.required),
            success,
            success,
        ]
        self.prepare()
        self.assertEqual(
            self.commands()[1],
            ["component", "add", "--toolchain", self.channel, "rustfmt", "clippy"],
        )
        self.assertNotIn("toolchain", [command[0] for command in self.commands()])

    def test_repairs_missing_target_and_reuses_a_complete_toolchain(self) -> None:
        success = subprocess.CompletedProcess([], 0, "", "")
        requested = subprocess.CompletedProcess([], 0, self.target + "\n", "")
        self.run_rustup.side_effect = [
            self.components(self.required),
            success,
            success,
            self.components(self.required),
            requested,
            success,
            success,
        ]
        self.prepare()
        self.assertEqual(
            self.commands()[2],
            ["target", "add", "--toolchain", self.channel, self.target],
        )
        self.run_rustup.reset_mock()
        self.run_rustup.side_effect = [
            self.components(self.required),
            requested,
            success,
            success,
        ]
        self.prepare()
        self.assertEqual(
            [command[:2] for command in self.commands()],
            [
                ["component", "list"],
                ["target", "list"],
                ["run", self.channel],
                ["run", self.channel],
            ],
        )

    def test_reports_components_still_missing_after_repair(self) -> None:
        self.project.capabilities = ()
        incomplete = self.components(self.minimal)
        self.run_rustup.side_effect = [
            incomplete,
            subprocess.CompletedProcess([], 0, "", ""),
            incomplete,
        ]
        with self.assertRaisesRegex(
            RuntimeError, "Missing components: rustfmt, clippy"
        ):
            self.prepare()

    def test_reports_rustup_listing_error_after_install(self) -> None:
        missing = subprocess.CompletedProcess([], 1, "", "toolchain is not installed")
        self.run_rustup.side_effect = (
            missing,
            subprocess.CompletedProcess([], 0, "", ""),
            subprocess.CompletedProcess([], 1, "", "broken manifest\n"),
        )
        with self.assertRaisesRegex(
            RuntimeError,
            "Cannot list installed Rust 1.97.1 components: broken manifest",
        ):
            self.prepare()
