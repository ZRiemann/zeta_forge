"""Explicit installation of the shared Android tools on Debian-family hosts."""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass
from zipfile import ZipFile

from .android_toolchain import (
    AndroidRequirements,
    android_environment,
    find_jdk,
    is_executable,
    missing_sdk_packages,
    require_android_environment,
    sdk_directory,
    sdkmanager,
)
from .build_log import log
from .debian_prep import validate_debian_platform
from .host_toolchains import download
from .process import require_command, run_command
from .state_io import file_digest, writer_lock


@dataclass(frozen=True)
class GoogleArchive:
    url: str
    sha256: str
    directory: str
    executable: str


# Linux artifacts and checksums published at https://developer.android.com/studio.
COMMAND_LINE_TOOLS_BUILD = "15859902"
COMMAND_LINE_TOOLS = GoogleArchive(
    f"https://dl.google.com/android/repository/commandlinetools-linux-{COMMAND_LINE_TOOLS_BUILD}_latest.zip",
    "4e4c464f145a7512b57d088ac6c278c03c9eea610886b35a5e0804e74eedf583",
    "cmdline-tools",
    "bin/sdkmanager",
)
STUDIO = GoogleArchive(
    "https://edgedl.me.gvt1.com/android/studio/ide-zips/2026.2.2.10/android-studio-rabbit2-patch2-linux.tar.gz",
    "0ca322d00c07d6f15703abd1b4ff79b9942a1b51f75a9703fc1d09e1cf249f45",
    "android-studio",
    "bin/studio.sh",
)
LICENSE_URL = "https://developer.android.com/studio/terms"


def install_jdk(major: int, environment: dict[str, str]) -> None:
    sudo = []
    if os.geteuid() != 0:
        sudo = [require_command("sudo")]
        proxies = sorted(name for name in environment if name.lower() in {
            "http_proxy", "https_proxy", "all_proxy", "no_proxy",
        } and environment[name])
        if proxies:
            sudo.append(f"--preserve-env={','.join(proxies)}")
    run_command([*sudo, "apt-get", "install", "-y", f"openjdk-{major}-jdk"], env=environment)


def install_archive(spec: GoogleArchive, destination: Path) -> None:
    if os.path.lexists(destination):
        raise RuntimeError(f"Cannot install Android tools over existing path {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".forge-android-", dir=destination.parent) as temporary:
        stage = Path(temporary)
        archive = stage / "download"
        unpacked = stage / "unpacked"
        log("I", f"Downloading {spec.url.rsplit('/', 1)[-1]}")
        download(spec.url, archive)
        if file_digest(archive) != spec.sha256:
            raise RuntimeError(f"SHA-256 mismatch for {spec.url}")
        if spec.url.endswith(".zip"):
            with ZipFile(archive) as package:
                package.extractall(unpacked)
        else:
            with tarfile.open(archive, "r:gz") as package:
                package.extractall(unpacked, filter="data")

        payload = unpacked / spec.directory
        executable = payload / spec.executable
        if not executable.is_file():
            raise RuntimeError(f"Archive does not contain {spec.directory}/{spec.executable}")
        if spec.url.endswith(".zip"):
            for tool in executable.parent.iterdir():
                if tool.is_file():
                    tool.chmod(tool.stat().st_mode | 0o111)
        if not is_executable(executable):
            raise RuntimeError(f"Archive entry is not executable: {spec.executable}")
        payload.rename(destination)


def confirm_archive_license(interactive: bool) -> None:
    if interactive:
        log("I", f"Review the Android SDK terms at {LICENSE_URL}.")
        try:
            if input("Accept the terms and download the Android tools? [y/N] ").strip().lower() in ("y", "yes"):
                return
        except EOFError:
            pass
        raise RuntimeError("Android SDK terms were not accepted")
    raise RuntimeError(f"Review {LICENSE_URL}, then use --accept-android-licenses to authorize downloads")


def install_sdk_packages(
    manager: Path, sdk: Path, packages: list[str], environment: dict[str, str],
    *, accept_licenses: bool, interactive: bool,
) -> None:
    log("I", f"Installing into {sdk}: {', '.join(packages)}")
    answers = None if interactive else ""
    if accept_licenses:
        answers = "y\n" * len(packages)
    proxy_options = []
    proxies = getproxies()
    proxy_url = proxies.get("https") or proxies.get("all")
    if proxy_url and not proxy_bypass("dl.google.com"):
        proxy = urlsplit(proxy_url)
        if proxy.hostname and proxy.port and not proxy.username and not proxy.password:
            if proxy.scheme == "http" or proxy.scheme.startswith("socks"):
                proxy_type = "socks" if proxy.scheme.startswith("socks") else "http"
                proxy_options = [
                    f"--proxy={proxy_type}", f"--proxy_host={proxy.hostname}", f"--proxy_port={proxy.port}",
                ]
    result = subprocess.run(
        [manager, f"--sdk_root={sdk}", *proxy_options, "--install", *packages],
        env=environment, input=answers, text=True, check=False,
    )
    if result.returncode:
        hint = " Review the SDK terms and retry with --accept-android-licenses if needed." if not accept_licenses else ""
        raise RuntimeError(f"sdkmanager exited with status {result.returncode}.{hint}")


def install_studio(home: Path) -> None:
    directory = home / ".local" / "opt" / "android-studio"
    executable = directory / STUDIO.executable
    launcher = home / ".local" / "bin" / "android-studio"
    desktop = home / ".local" / "share" / "applications" / "android-studio.desktop"
    if os.path.lexists(launcher) and not (launcher.is_symlink() and launcher.resolve() == executable.resolve()):
        raise RuntimeError(f"Android Studio launcher path is already occupied: {launcher}")
    if not is_executable(executable):
        install_archive(STUDIO, directory)
    if not launcher.is_symlink():
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.symlink_to(executable)
    if not os.path.lexists(desktop):
        desktop.parent.mkdir(parents=True, exist_ok=True)
        # Desktop entries require double quoting rather than POSIX shell quoting.
        command = str(executable).replace("%", "%%")
        for character in '\\"`$':
            command = command.replace(character, f"\\{character}")
        command = command.replace("\\", "\\\\")
        with desktop.open("x", encoding="utf-8") as stream:
            stream.write(
                "[Desktop Entry]\nType=Application\nName=Android Studio\n"
                f'Exec="{command}"\nIcon={directory / "bin/studio.png"}\n'
                "Terminal=false\nCategories=Development;IDE;\nStartupWMClass=jetbrains-studio\n"
            )


def prepare_android(project: Path, *, with_studio: bool, accept_licenses: bool) -> None:
    validate_debian_platform()
    if platform.machine() != "x86_64":
        raise RuntimeError("Forge Android preparation requires an x86-64 host")
    requirements = AndroidRequirements.from_project(project)
    home = Path.home()
    environment = dict(os.environ)
    sdk = sdk_directory(project, home, environment)
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    studio = home / ".local" / "opt" / "android-studio" / STUDIO.executable

    with writer_lock(sdk / ".forge-android.lock"):
        manager = sdkmanager(sdk)
        needs_studio_archive = with_studio and not is_executable(studio)
        if (manager is None or needs_studio_archive) and not accept_licenses:
            confirm_archive_license(interactive)

        jdk = find_jdk(requirements.jdk_major, environment)
        if jdk is None and not environment.get("JAVA_HOME"):
            install_jdk(requirements.jdk_major, environment)
            jdk = find_jdk(requirements.jdk_major, environment)
        if jdk is None:
            raise RuntimeError(f"JDK {requirements.jdk_major} is unavailable. Set JAVA_HOME to that JDK or unset it.")
        environment = android_environment(environment, sdk, jdk)

        if manager is None:
            destination = sdk / "cmdline-tools" / "latest"
            if os.path.lexists(destination):
                destination = destination.with_name(COMMAND_LINE_TOOLS_BUILD)
            install_archive(COMMAND_LINE_TOOLS, destination)
            manager = destination / COMMAND_LINE_TOOLS.executable

        missing = missing_sdk_packages(sdk, requirements)
        if missing:
            install_sdk_packages(
                manager, sdk, missing, environment, accept_licenses=accept_licenses, interactive=interactive,
            )
            remaining = missing_sdk_packages(sdk, requirements)
            if remaining:
                hint = " Confirm the package licenses or use --accept-android-licenses." if not accept_licenses else ""
                raise RuntimeError(f"sdkmanager did not prepare {', '.join(remaining)}.{hint}")
        require_android_environment(project, environment)

    if with_studio:
        with writer_lock(home / ".local" / "opt" / ".forge-android-studio.lock"):
            install_studio(home)
        log("I", f"Android Studio ready at {studio}")
    log("I", f"Android SDK ready at {sdk} with JDK {requirements.jdk_major}")
