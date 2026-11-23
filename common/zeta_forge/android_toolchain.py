"""Project Android requirements and read-only host checks shared with Gradle."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


def _properties(path: Path) -> dict[str, str]:
    # The Forge-owned keys use plain key=value lines. Gradle reads the same file.
    properties = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.strip().partition("=")
        if separator and not key.startswith(("#", "!")):
            properties[key.strip()] = value.strip()
    return properties


@dataclass(frozen=True)
class AndroidRequirements:
    jdk_major: int
    compile_sdk: int
    build_tools_version: str
    ndk_version: str | None

    @classmethod
    def from_project(cls, project: Path) -> AndroidRequirements:
        path = project / "gradle.properties"
        properties = _properties(path)

        def read(name: str, pattern: str, *, optional: bool = False) -> str:
            key = f"zeta.android.{name}"
            value = properties.get(key, "")
            if not (optional and not value) and not re.fullmatch(pattern, value):
                raise ValueError(f"Invalid or missing {key} in {path}")
            return value

        version = r"[0-9]+\.[0-9]+\.[0-9]+"
        return cls(
            jdk_major=int(read("jdkMajor", r"[1-9][0-9]?")),
            compile_sdk=int(read("compileSdk", r"[1-9][0-9]{0,2}")),
            build_tools_version=read("buildToolsVersion", version),
            ndk_version=read("ndkVersion", version, optional=True) or None,
        )


def prepare_command(project: Path) -> str:
    script = Path(__file__).resolve().parents[1] / "prepare_debian.py"
    return shlex.join(("python3", str(script), "--toolchain", "android", "--android-project", str(project)))


def sdk_directory(project: Path, home: Path, environment: Mapping[str, str]) -> Path:
    paths = {
        name: Path(environment[name]).expanduser().resolve()
        for name in ("ANDROID_HOME", "ANDROID_SDK_ROOT")
        if environment.get(name)
    }
    local_properties = project / "local.properties"
    if local_properties.is_file():
        sdk_dir = _properties(local_properties).get("sdk.dir")
        if sdk_dir:
            # Java Properties escapes spaces, colons and backslashes in paths.
            path = Path(re.sub(r"\\(.)", r"\1", sdk_dir))
            paths["local.properties sdk.dir"] = (project / path).resolve()
    if len(set(paths.values())) > 1:
        details = ", ".join(f"{name}={path}" for name, path in paths.items())
        raise ValueError(f"Conflicting Android SDK locations: {details}")
    return next(iter(paths.values()), home / "Android" / "Sdk")


def is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def sdkmanager(sdk: Path) -> Path | None:
    tools = sdk / "cmdline-tools"
    versions = (path for path in tools.glob("*") if re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", path.name))
    newest_first = sorted(versions, key=lambda path: tuple(map(int, path.name.split("."))), reverse=True)
    for directory in (tools / "latest", *newest_first):
        candidate = directory / "bin" / "sdkmanager"
        if is_executable(candidate):
            return candidate
    return None


def missing_sdk_packages(sdk: Path, requirements: AndroidRequirements) -> list[str]:
    packages = []
    if not is_executable(sdk / "platform-tools" / "adb"):
        packages.append("platform-tools")
    platform = f"android-{requirements.compile_sdk}"
    if not (sdk / "platforms" / platform / "android.jar").is_file():
        packages.append(f"platforms;{platform}")
    build_tools = requirements.build_tools_version
    if not is_executable(sdk / "build-tools" / build_tools / "aapt2"):
        packages.append(f"build-tools;{build_tools}")
    ndk = requirements.ndk_version
    if ndk and not is_executable(sdk / "ndk" / ndk / "ndk-build"):
        packages.append(f"ndk;{ndk}")
    return packages


def find_jdk(major: int, environment: Mapping[str, str]) -> Path | None:
    java_home = environment.get("JAVA_HOME")
    if java_home:
        candidates = [Path(java_home).expanduser().resolve()]
    else:
        java = shutil.which("java", path=environment.get("PATH", os.defpath))
        candidates = [Path(java).resolve().parent.parent] if java else []
        candidates.extend(sorted(Path("/usr/lib/jvm").glob(f"java-{major}-*")))
    for home in dict.fromkeys(candidates):
        java = home / "bin" / "java"
        javac = home / "bin" / "javac"
        if not is_executable(java) or not is_executable(javac):
            continue
        try:
            result = subprocess.run(
                [javac, "-version"], env=environment, text=True, capture_output=True,
                check=False, timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RuntimeError(f"Cannot check JDK at {home}: {error}") from error
        if result.returncode == 0 and re.search(rf"\bjavac {major}(?:\D|$)", result.stdout + result.stderr):
            return home
    return None


def android_environment(environment: Mapping[str, str], sdk: Path, jdk: Path) -> dict[str, str]:
    return dict(environment, ANDROID_HOME=str(sdk), ANDROID_SDK_ROOT=str(sdk), JAVA_HOME=str(jdk))


def require_android_environment(project: Path, environment: Mapping[str, str]) -> dict[str, str]:
    requirements = AndroidRequirements.from_project(project)
    sdk = sdk_directory(project, Path.home(), environment)
    jdk = find_jdk(requirements.jdk_major, environment)
    missing = missing_sdk_packages(sdk, requirements)
    if sdkmanager(sdk) is None:
        missing.insert(0, "Android command-line tools")
    if jdk is None:
        missing.insert(0, f"JDK {requirements.jdk_major} (check JAVA_HOME if set)")
    if missing or jdk is None:
        raise RuntimeError(f"Missing {', '.join(missing)} for SDK {sdk}. Run {prepare_command(project)}")
    return android_environment(environment, sdk, jdk)
