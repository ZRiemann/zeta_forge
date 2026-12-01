from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

from .config import RepoConfig
from .process import run_command


def _read_os_release() -> dict[str, str]:
    os_release = Path("/etc/os-release")
    if not os_release.is_file():
        raise RuntimeError("Unsupported system: /etc/os-release not found")

    values: dict[str, str] = {}
    for raw_line in os_release.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        values[key] = raw_value.strip().strip('"')
    return values


def validate_debian_platform() -> None:
    values = _read_os_release()
    distribution_id = values.get("ID", "")
    distribution_like = values.get("ID_LIKE", "")
    like_parts = set(distribution_like.split())
    if distribution_id not in {"debian", "ubuntu"} and "debian" not in like_parts:
        raise RuntimeError("This script currently supports Debian-family distributions with apt")
    if not shutil.which("apt-get"):
        raise RuntimeError("Unsupported system: apt-get not found")


class DebianPreparer:
    base_packages = [
        "ca-certificates",
        "curl",
        "git",
        "unzip",
        "zip",
        "tar",
        "xz-utils",
        "file",
        "patch",
        "patchelf",
        "software-properties-common",
    ]
    build_packages = [
        "build-essential",
        "cmake",
        "ninja-build",
        "pkg-config",
        "ccache",
        "gdb",
        # HPX enables the MPI parcelport in the default Forge build.
        "libopenmpi-dev",
        "openmpi-bin",
    ]
    source_helper_packages = [
        "autoconf",
        "automake",
        "libtool",
        "m4",
        "perl",
        "nasm",
        "bison",
        "flex",
    ]
    python_packages = [
        "python3",
        "python3-dev",
    ]

    def __init__(self, *, script_path: Path, repo_config: RepoConfig, python_version: str | None = None) -> None:
        self.script_path = script_path.resolve()
        self.repo_config = repo_config
        self.common_dir = self.script_path.parent
        self.forge_root = repo_config.forge_root
        self.sudo_prefix = ["sudo"] if shutil.which("sudo") else []
        self.python_version = python_version

    def _run_apt(self, *args: str, noninteractive: bool = False) -> None:
        env = dict(self.repo_config.env)
        proxy_names = ("http_proxy", "https_proxy", "no_proxy")
        for name in proxy_names:
            value = env.get(name) or env.get(name.upper())
            if value:
                env[name] = value
        if not env.get("https_proxy") and env.get("http_proxy"):
            env["https_proxy"] = env["http_proxy"]

        sudo_prefix = list(self.sudo_prefix)
        active_proxy_names = [name for name in proxy_names if env.get(name)]
        if sudo_prefix and active_proxy_names:
            sudo_prefix.append(f"--preserve-env={','.join(active_proxy_names)}")
        if noninteractive:
            env["DEBIAN_FRONTEND"] = "noninteractive"
        run_command([*sudo_prefix, "apt-get", *args], env=env)

    def apt_install(self, packages: list[str]) -> None:
        self._run_apt("install", "-y", *packages, noninteractive=True)

    def ensure_user_local_bin_on_path(self) -> None:
        export_line = 'export PATH="$HOME/.local/bin:$PATH"'
        for shell_rc in [Path.home() / ".profile", Path.home() / ".bashrc"]:
            if not shell_rc.exists():
                shell_rc.touch()
            content = shell_rc.read_text(encoding="utf-8") if shell_rc.stat().st_size else ""
            if export_line not in content:
                with shell_rc.open("a", encoding="utf-8") as handle:
                    if content and not content.endswith("\n"):
                        handle.write("\n")
                    handle.write("\n")
                    handle.write(f"{export_line}\n")
        os.environ["PATH"] = f"{Path.home() / '.local' / 'bin'}{os.pathsep}{os.environ.get('PATH', '')}"
        self.repo_config.env["PATH"] = os.environ["PATH"]

    def install_or_upgrade_uv(self) -> None:
        uv_cmd = Path.home() / ".local" / "bin" / "uv"
        if uv_cmd.is_file() and os.access(uv_cmd, os.X_OK):
            update_result = run_command(
                [uv_cmd, "self", "update"],
                env=self.repo_config.env,
                check=False,
                capture_output=True,
            )
            if update_result.returncode != 0:
                print(
                    "uv self update is unavailable for the current installation; continuing with the existing uv binary",
                    file=sys.stderr,
                )
        else:
            run_command(["sh", "-c", "curl -LsSf https://astral.sh/uv/install.sh | sh"], env=self.repo_config.env)
        if not uv_cmd.is_file():
            raise RuntimeError("uv installation failed")

    def install_or_upgrade_conan(self) -> None:
        uv_cmd = Path.home() / ".local" / "bin" / "uv"
        conan_cmd = Path.home() / ".local" / "bin" / "conan"

        install_command = [uv_cmd, "tool", "install"]
        if self.python_version:
            run_command([uv_cmd, "python", "install", self.python_version], env=self.repo_config.env)
            install_command.extend(["--python", self.python_version])
        install_command.append("conan>=2,<3")

        uninstall = run_command(
            [uv_cmd, "tool", "uninstall", "conan", "--color", "never"],
            env=self.repo_config.env,
            check=False,
            capture_output=True,
        )
        diagnostic = uninstall.stderr.strip()
        if uninstall.returncode == 0:
            sys.stdout.write(uninstall.stdout)
            sys.stderr.write(uninstall.stderr)
        elif uninstall.returncode == 2 and "error: `conan` is not installed" in diagnostic.splitlines():
            print("==> No uv-managed Conan installation found. Installing Conan 2 for the first time.")
        else:
            message = diagnostic or uninstall.stdout.strip() or "no output from uv"
            raise RuntimeError(f"uv could not uninstall Conan (exit {uninstall.returncode}): {message}")

        run_command(install_command, env=self.repo_config.env)

        if not conan_cmd.is_file():
            raise RuntimeError("Conan installation failed")

        version_result = run_command([conan_cmd, "--version"], env=self.repo_config.env, capture_output=True)
        if self.python_version:
            print(f"Using {version_result.stdout.strip()} with Python {self.python_version}")
        else:
            print(f"Using {version_result.stdout.strip()} with the active ZetaX/uv Python environment")

        conan_home = run_command([conan_cmd, "config", "home"], env=self.repo_config.env, capture_output=True)
        default_profile = Path(conan_home.stdout.strip()) / "profiles" / "default"
        if default_profile.is_file():
            print(f"Using existing Conan default profile at {default_profile}")
        else:
            print("==> Creating the Conan default profile")
            run_command([conan_cmd, "profile", "detect"], env=self.repo_config.env)

    def update_submodules(self) -> None:
        git_dir = self.forge_root / ".git"
        if git_dir.exists() or run_command(["git", "-C", self.forge_root, "rev-parse", "--git-dir"], env=self.repo_config.env, check=False).returncode == 0:
            run_command(["git", "-C", self.forge_root, "submodule", "update", "--init", "--recursive"], env=self.repo_config.env)

    def print_summary(self) -> None:
        print(
            f"""

Environment preparation completed.

Installed toolchain layers:
1. Base tools: git, curl, archive utilities
2. Native build tools: gcc/g++, cmake, ninja, pkg-config; Open MPI development files and tools
3. Source-build helpers: autotools, perl, nasm, flex, bison
4. Python toolchain: python3, uv, Conan 2

Suggested next steps:
1. source \"$HOME/.profile\"
2. cd \"{self.forge_root}\"
3. ./zbuild.py build deps grpc hpx folly nng
4. ./zbuild.py install deps grpc hpx folly nng
""".rstrip()
        )

    def run(self, *, extra_packages: tuple[str, ...] = ()) -> None:
        validate_debian_platform()
        print("==> Updating apt package index")
        self._run_apt("update")

        print("==> Installing base command-line tools")
        self.apt_install(self.base_packages)

        print("==> Installing build toolchain")
        self.apt_install(self.build_packages)

        print("==> Installing source-build helpers for Conan dependencies")
        self.apt_install(self.source_helper_packages)

        print("==> Installing Python tooling")
        self.apt_install(self.python_packages)

        if extra_packages:
            print("==> Installing project development packages")
            self.apt_install(list(extra_packages))

        print("==> Ensuring ~/.local/bin is on PATH")
        self.ensure_user_local_bin_on_path()

        print("==> Installing uv")
        self.install_or_upgrade_uv()

        print("==> Installing Conan 2 through uv")
        self.install_or_upgrade_conan()

        print("==> Initializing repository submodules")
        self.update_submodules()
