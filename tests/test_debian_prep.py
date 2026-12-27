from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

FORGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FORGE / "common"))

import prepare_debian
from zeta_forge import debian_prep, trader_preparation
from zeta_forge.config import load_repo_config
from zeta_forge.process import CommandError


class DebianPreparationTest(unittest.TestCase):
    def make_preparer(
        self, environment: dict[str, str], *, has_sudo: bool = True,
    ) -> debian_prep.DebianPreparer:
        script = FORGE / "common" / "prepare_debian.py"
        with mock.patch.dict(os.environ, environment, clear=True):
            config = load_repo_config(script)
        sudo = "/usr/bin/sudo" if has_sudo else None
        with mock.patch.object(debian_prep.shutil, "which", return_value=sudo):
            return debian_prep.DebianPreparer(script_path=script, repo_config=config)

    def test_update_and_installs_preserve_proxy_without_logging_its_value(self) -> None:
        proxies = {
            "http_proxy": "http://proxy.example:8080",
            "https_proxy": "http://secure-proxy.example:8080",
            "no_proxy": "localhost,apt.example",
        }
        prepare = self.make_preparer({
            **proxies,
            "HTTP_PROXY": "http://other-proxy.example:8080",
            "HTTPS_PROXY": "http://other-proxy.example:8080",
            "NO_PROXY": "other.example",
        })
        output = io.StringIO()
        with (
            mock.patch.object(debian_prep, "validate_debian_platform"),
            mock.patch.multiple(
                prepare,
                ensure_user_local_bin_on_path=mock.DEFAULT,
                install_or_upgrade_uv=mock.DEFAULT,
                install_or_upgrade_conan=mock.DEFAULT,
                update_submodules=mock.DEFAULT,
            ),
            mock.patch("zeta_forge.process.subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run,
            contextlib.redirect_stdout(output),
        ):
            prepare.run(extra_packages=("project-package",))

        prefix = ["sudo", "--preserve-env=http_proxy,https_proxy,no_proxy", "apt-get"]
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [*prefix, "update"],
            [*prefix, "install", "-y", *prepare.base_packages],
            [*prefix, "install", "-y", *prepare.build_packages],
            [*prefix, "install", "-y", *prepare.source_helper_packages],
            [*prefix, "install", "-y", *prepare.python_packages],
            [*prefix, "install", "-y", "project-package"],
        ])
        for call in run.call_args_list:
            env = call.kwargs["env"]
            self.assertEqual({name: env[name] for name in proxies}, proxies)
        self.assertNotIn("DEBIAN_FRONTEND", run.call_args_list[0].kwargs["env"])
        self.assertEqual(run.call_args_list[1].kwargs["env"]["DEBIAN_FRONTEND"], "noninteractive")
        self.assertIn("--preserve-env=http_proxy,https_proxy,no_proxy", output.getvalue())
        self.assertNotIn("proxy.example", output.getvalue())

    def test_uppercase_proxy_and_https_fallback_without_sudo(self) -> None:
        proxy = "http://proxy.example:8080"
        prepare = self.make_preparer(
            {"HTTP_PROXY": proxy, "NO_PROXY": "localhost", "https_proxy": ""},
            has_sudo=False,
        )
        with mock.patch.object(debian_prep, "run_command") as run:
            prepare.apt_install(["curl"])

        self.assertEqual(run.call_args.args[0], ["apt-get", "install", "-y", "curl"])
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["http_proxy"], proxy)
        self.assertEqual(env["https_proxy"], proxy)
        self.assertEqual(env["no_proxy"], "localhost")
        self.assertNotIn("http_proxy", prepare.repo_config.env)

    def test_https_only_proxy_does_not_set_http_proxy(self) -> None:
        proxy = "http://secure-proxy.example:8080"
        prepare = self.make_preparer({"HTTPS_PROXY": proxy})
        with mock.patch.object(debian_prep, "run_command") as run:
            prepare.apt_install(["curl"])

        self.assertEqual(
            run.call_args.args[0], ["sudo", "--preserve-env=https_proxy", "apt-get", "install", "-y", "curl"],
        )
        self.assertEqual(run.call_args.kwargs["env"]["https_proxy"], proxy)
        self.assertNotIn("http_proxy", run.call_args.kwargs["env"])

    def test_no_proxy_environment_uses_regular_sudo_command(self) -> None:
        prepare = self.make_preparer({})
        with mock.patch.object(debian_prep, "run_command") as run:
            prepare.apt_install(["curl"])

        self.assertEqual(run.call_args.args[0], ["sudo", "apt-get", "install", "-y", "curl"])
        self.assertFalse({"http_proxy", "https_proxy", "no_proxy"} & run.call_args.kwargs["env"].keys())

    def test_conan_install_and_profile_creation_on_a_clean_host(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            bin_dir = home / ".local" / "bin"
            bin_dir.mkdir(parents=True)
            conan_home = home / "custom-conan-home"
            prepare = self.make_preparer({"CONAN_HOME": str(conan_home)})
            uv = str(bin_dir / "uv")
            conan = str(bin_dir / "conan")
            uninstall = [uv, "tool", "uninstall", "conan", "--color", "never"]
            install = [uv, "tool", "install", "conan>=2,<3"]
            detect = [conan, "profile", "detect"]

            def run_command(args: list[str], *, env: dict[str, str], **_: object) -> subprocess.CompletedProcess[str]:
                self.assertEqual(env["CONAN_HOME"], str(conan_home))
                if args == uninstall:
                    if not Path(conan).is_file():
                        return subprocess.CompletedProcess(args, 2, "", "error: `conan` is not installed\n")
                    Path(conan).unlink()
                    return subprocess.CompletedProcess(args, 0, "", "Uninstalled 1 executable: conan\n")
                if args == install:
                    Path(conan).touch()
                if args == detect:
                    profile = conan_home / "profiles" / "default"
                    profile.parent.mkdir(parents=True)
                    profile.write_text("[settings]\nos=Linux\n", encoding="utf-8")
                outputs = {
                    (conan, "--version"): "Conan version 2.34.0\n",
                    (conan, "config", "home"): f"{conan_home}\n",
                }
                return subprocess.CompletedProcess(args, 0, stdout=outputs.get(tuple(args), ""))

            with (
                mock.patch.object(Path, "home", return_value=home),
                mock.patch("zeta_forge.process.subprocess.run", side_effect=run_command) as run,
                contextlib.redirect_stdout(io.StringIO()) as output,
                contextlib.redirect_stderr(io.StringIO()) as errors,
            ):
                prepare.install_or_upgrade_conan()

                self.assertEqual([call.args[0] for call in run.call_args_list], [
                    uninstall, install, [conan, "--version"], [conan, "config", "home"], detect,
                ])
                self.assertIn("Installing Conan 2 for the first time", output.getvalue())
                self.assertIn("Creating the Conan default profile", output.getvalue())
                self.assertEqual(errors.getvalue(), "")

                run.reset_mock()
                prepare.install_or_upgrade_conan()
                self.assertEqual([call.args[0] for call in run.call_args_list], [
                    uninstall, install, [conan, "--version"], [conan, "config", "home"],
                ])
                self.assertIn("Uninstalled 1 executable: conan", errors.getvalue())
                self.assertIn("Using existing Conan default profile", output.getvalue())

    def test_unexpected_conan_uninstall_failure_stops_preparation(self) -> None:
        prepare = self.make_preparer({})
        with (
            mock.patch("zeta_forge.process.subprocess.run", return_value=subprocess.CompletedProcess(
                [], 2, "", "error: Permission denied\n",
            )) as run,
            contextlib.redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RuntimeError, r"uv could not uninstall Conan .*Permission denied"),
        ):
            prepare.install_or_upgrade_conan()
        run.assert_called_once()

    def test_conan_default_profile_failure_stops_preparation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            conan = home / ".local" / "bin" / "conan"
            conan.parent.mkdir(parents=True)
            conan.touch()
            prepare = self.make_preparer({})
            with (
                mock.patch.object(Path, "home", return_value=home),
                mock.patch("zeta_forge.process.subprocess.run", side_effect=[
                    subprocess.CompletedProcess([], 0, "", ""),
                    subprocess.CompletedProcess([], 0),
                    subprocess.CompletedProcess([], 0, stdout="Conan version 2.34.0\n"),
                    subprocess.CompletedProcess([], 0, stdout=f"{home / '.conan2'}\n"),
                    subprocess.CompletedProcess([], 1),
                ]),
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaisesRegex(CommandError, r"profile detect"),
            ):
                prepare.install_or_upgrade_conan()


class TraderPreparationTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.forge = self.root / "zeta_forge"
        self.trader = self.root / "zeta_trader"
        self.zpp = self.root / "zpp"
        self.vault = self.root / "zeta_vault"
        for checkout in (self.forge, self.trader, self.zpp, self.vault):
            checkout.mkdir()
            (checkout / "zbuild.py").touch()
        (self.trader / "zeta-rust.toml").touch()
        script = FORGE / "common/prepare_debian.py"
        config = replace(load_repo_config(script), zetax_root=self.root, forge_root=self.forge)
        self.preparer = debian_prep.DebianPreparer(script_path=script, repo_config=config)
        self.request = prepare_debian.Request("build", "release", 2, None)

    def test_project_option_dispatches_once(self) -> None:
        with (
            mock.patch.object(sys, "argv", [str(self.preparer.script_path), "--project", "zeta_trader"]),
            mock.patch.object(prepare_debian, "load_repo_config", return_value=self.preparer.repo_config),
            mock.patch.object(prepare_debian, "DebianPreparer", return_value=self.preparer),
            mock.patch.object(prepare_debian, "prepare_trader") as prepare,
            mock.patch.object(prepare_debian.NativeEngine, "prepare_install") as native,
        ):
            self.assertEqual(prepare_debian.main(), 0)
            prepare.assert_called_once_with(self.preparer, mock.ANY, prepare_native=mock.ANY)
            prepare.call_args.kwargs["prepare_native"]()
        native.assert_called_once_with(mock.ANY, ("deps", "hpx", "nng"))
        request = native.call_args.args[0]
        self.assertEqual((request.action, request.profile), ("build", "release"))

    def test_one_call_prepares_every_release_dependency_in_order(self) -> None:
        steps = mock.Mock()
        with (
            mock.patch.object(self.preparer, "run", steps.host),
            mock.patch.object(trader_preparation.shutil, "which", return_value=None),
            mock.patch.object(trader_preparation, "ensure_rust_toolchain", steps.rust),
            mock.patch.object(trader_preparation, "run_command", steps.command),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            trader_preparation.prepare_trader(self.preparer, self.request, prepare_native=steps.native)

        expected = (
            (self.zpp, "install", "zpp", "zpp_nng", "zpp_hpx"),
            (self.vault, "install", "zeta_vault_cpp"),
            (self.trader, "fetch", "zeta_owl"),
            (self.trader, "doctor"),
        )
        self.assertEqual(steps.mock_calls, [
            mock.call.host(extra_packages=(
                "libclang-dev", "libwebkit2gtk-4.1-dev", "libsoup-3.0-dev", "libssl-dev", "libxdo-dev",
                "nodejs", "npm",
            )),
            mock.call.rust(self.forge, self.trader),
            mock.call.native(),
            *(
                mock.call.command(
                    [sys.executable, checkout / "zbuild.py", *arguments, "--profile", "release"],
                    cwd=checkout, env=self.preparer.repo_config.env,
                )
                for checkout, *arguments in expected
            ),
            mock.call.command(
                ["cmake", "-S", self.trader, "-B", mock.ANY, "-G", "Ninja",
                 *self.preparer.repo_config.layout("Release").cmake_arguments(),
                 "-DZETA_TRADER_BUILD_TESTS=OFF"],
                cwd=self.trader, env=self.preparer.repo_config.env,
            ),
        ])
        self.assertIn("ZETA_PREPARE_DONE status=0", output.getvalue())

    def test_debug_selection_reaches_every_command(self) -> None:
        with (
            mock.patch.object(self.preparer, "run"),
            mock.patch.object(trader_preparation, "ensure_rust_toolchain"),
            mock.patch.object(trader_preparation, "run_command") as run,
        ):
            trader_preparation.prepare_trader(
                self.preparer, replace(self.request, profile="debug"), prepare_native=mock.Mock(),
            )
        for call in run.call_args_list[:-1]:
            self.assertEqual(call.args[0][-2:], ["--profile", "debug"])
        self.assertIn("-DCMAKE_BUILD_TYPE=Debug", run.call_args.args[0])
        self.assertIn(f"-DCMAKE_INSTALL_PREFIX={self.preparer.repo_config.install_root}/Debug",
                      run.call_args.args[0])

    def test_failed_publication_stops_before_downstream_commands(self) -> None:
        native = mock.Mock(side_effect=CommandError("publication failed"))
        with (
            mock.patch.object(self.preparer, "run") as host,
            mock.patch.object(trader_preparation.shutil, "which", return_value="/existing/tool"),
            mock.patch.object(trader_preparation, "ensure_rust_toolchain"),
            mock.patch.object(trader_preparation, "run_command") as run,
            contextlib.redirect_stdout(io.StringIO()) as output,
            self.assertRaisesRegex(CommandError, "publication failed"),
        ):
            trader_preparation.prepare_trader(self.preparer, self.request, prepare_native=native)
        run.assert_not_called()
        self.assertNotIn("nodejs", host.call_args.kwargs["extra_packages"])
        self.assertNotIn("ZETA_PREPARE_DONE status=0", output.getvalue())

    def test_failed_trader_configure_does_not_report_ready(self) -> None:
        def command(args: list[object], **_: object) -> None:
            if args[0] == "cmake":
                raise CommandError("native configure failed")

        with (
            mock.patch.object(self.preparer, "run"),
            mock.patch.object(trader_preparation, "ensure_rust_toolchain"),
            mock.patch.object(trader_preparation, "run_command", side_effect=command),
            contextlib.redirect_stdout(io.StringIO()) as output,
            self.assertRaisesRegex(CommandError, "native configure failed"),
        ):
            trader_preparation.prepare_trader(self.preparer, self.request, prepare_native=mock.Mock())
        self.assertNotIn("ZETA_PREPARE_DONE status=0", output.getvalue())

    def test_missing_checkout_fails_before_installing_host_packages(self) -> None:
        (self.vault / "zbuild.py").unlink()
        native = mock.Mock()
        with (
            mock.patch.object(self.preparer, "run") as host,
            self.assertRaisesRegex(RuntimeError, "Missing zeta_vault checkout"),
        ):
            trader_preparation.prepare_trader(self.preparer, self.request, prepare_native=native)
        host.assert_not_called()
        native.assert_not_called()
