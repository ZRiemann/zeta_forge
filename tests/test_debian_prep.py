from __future__ import annotations

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

FORGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FORGE / "common"))

from zeta_forge import debian_prep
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
                print_summary=mock.DEFAULT,
            ),
            mock.patch("zeta_forge.process.subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run,
            contextlib.redirect_stdout(output),
        ):
            prepare.run()

        prefix = ["sudo", "--preserve-env=http_proxy,https_proxy,no_proxy", "apt-get"]
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            [*prefix, "update"],
            [*prefix, "install", "-y", *prepare.base_packages],
            [*prefix, "install", "-y", *prepare.build_packages],
            [*prefix, "install", "-y", *prepare.source_helper_packages],
            [*prefix, "install", "-y", *prepare.python_packages],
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
