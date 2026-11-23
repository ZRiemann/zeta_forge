from __future__ import annotations

import os
import shutil
import sys
import tarfile
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "common"))

from zeta_forge import android_setup
from zeta_forge.android_toolchain import require_android_environment, sdk_directory
from zeta_forge.state_io import file_digest

MANAGER = f"#!{sys.executable}\n" + '''
import os
import sys
from pathlib import Path

assert sys.argv[1] == f"--sdk_root={os.environ['ANDROID_HOME']}"
sdk = Path(os.environ["ANDROID_HOME"])
packages = sys.argv[sys.argv.index("--install") + 1:]
with (sdk / "installs").open("a") as log:
    log.write(" ".join(packages) + "\\n")
(sdk / "sdkmanager-options").write_text("\\n".join(sys.argv[2:sys.argv.index("--install")]))
if os.environ.get("REQUIRE_TEST_LICENSE") and sys.stdin.readline().strip() != "y":
    sys.exit(1)
for package in packages:
    group, _, version = package.partition(";")
    if group == "platform-tools":
        path = sdk / group / "adb"
    else:
        tool = {"platforms": "android.jar", "build-tools": "aapt2", "ndk": "ndk-build"}[group]
        path = sdk / group / version / tool
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o755)
'''


class AndroidPreparationTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)
        self.home = self.root / "home"
        self.sdk = self.root / "custom sdk"
        self.jdk = self.root / "jdk"
        self.project = self.make_project("android", "28.2.13676358")
        (self.jdk / "bin").mkdir(parents=True)
        for name in ("java", "javac"):
            path = self.jdk / "bin" / name
            path.write_text("#!/bin/sh\necho javac 17.0.21\n", encoding="utf-8")
            path.chmod(0o755)
        self.enterContext(mock.patch.dict(os.environ, {
            "PATH": os.defpath, "HOME": str(self.home), "JAVA_HOME": str(self.jdk),
            "ANDROID_HOME": str(self.sdk), "REQUIRE_TEST_LICENSE": "1",
        }, clear=True))
        self.enterContext(mock.patch.object(android_setup, "validate_debian_platform"))
        self.enterContext(mock.patch.object(android_setup.platform, "machine", return_value="x86_64"))
        self.enterContext(mock.patch.object(android_setup.sys.stdin, "isatty", return_value=False))
        self.enterContext(mock.patch.object(android_setup.sys.stdout, "isatty", return_value=False))

        command_line_archive = self.root / "tools.zip"
        with ZipFile(command_line_archive, "w") as archive:
            archive.writestr("cmdline-tools/bin/sdkmanager", MANAGER)
        self.enterContext(mock.patch.object(android_setup, "COMMAND_LINE_TOOLS", replace(
            android_setup.COMMAND_LINE_TOOLS, sha256=file_digest(command_line_archive),
        )))
        studio_directory = self.root / "android-studio/bin"
        studio_directory.mkdir(parents=True)
        (studio_directory / "studio.sh").touch(mode=0o755)
        studio_archive = self.root / "studio.tar.gz"
        with tarfile.open(studio_archive, "w:gz") as archive:
            archive.add(studio_directory.parent, arcname="android-studio")
        self.enterContext(mock.patch.object(android_setup, "STUDIO", replace(
            android_setup.STUDIO, sha256=file_digest(studio_archive),
        )))
        self.download = self.enterContext(mock.patch.object(
            android_setup, "download", side_effect=lambda url, path: shutil.copyfile(
                command_line_archive if url.endswith(".zip") else studio_archive, path,
            ),
        ))
        self.install_jdk = self.enterContext(mock.patch.object(android_setup, "install_jdk"))

    def make_project(self, name: str, ndk: str) -> Path:
        project = self.root / name
        project.mkdir()
        (project / "gradle.properties").write_text(
            "zeta.android.jdkMajor=17\n"
            "zeta.android.compileSdk=36\n"
            "zeta.android.buildToolsVersion=36.0.0\n"
            f"zeta.android.ndkVersion={ndk}\n",
            encoding="utf-8",
        )
        return project

    def prepare(self, *, studio: bool = False, accept_licenses: bool = True, project: Path | None = None) -> None:
        android_setup.prepare_android(project or self.project, with_studio=studio, accept_licenses=accept_licenses)

    def test_install_reuse_repair_and_side_by_side_versions(self) -> None:
        self.prepare()
        self.prepare(accept_licenses=False)
        self.assertEqual(self.download.call_count, 1)
        self.install_jdk.assert_not_called()
        installs = self.sdk / "installs"
        self.assertEqual(installs.read_text().splitlines(), [
            "platform-tools platforms;android-36 build-tools;36.0.0 ndk;28.2.13676358",
        ])
        (self.sdk / "platform-tools/adb").unlink()
        with self.assertRaisesRegex(RuntimeError, "platform-tools.*prepare_debian.py"):
            require_android_environment(self.project, os.environ)
        self.prepare(project=self.make_project("other-android", "27.3.13750724"))
        self.assertEqual(installs.read_text().splitlines()[-1], "platform-tools ndk;27.3.13750724")
        self.assertTrue((self.sdk / "ndk/28.2.13676358/ndk-build").is_file())
        resolved = require_android_environment(self.project, os.environ)
        self.assertEqual(resolved["ANDROID_SDK_ROOT"], str(self.sdk))
        self.assertEqual(resolved["JAVA_HOME"], str(self.jdk))

    def test_refuses_archive_download_and_sdk_install_without_consent(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "--accept-android-licenses"):
            self.prepare(accept_licenses=False)
        self.download.assert_not_called()
        self.prepare()
        (self.sdk / "platform-tools/adb").unlink()
        with self.assertRaisesRegex(RuntimeError, "--accept-android-licenses"):
            self.prepare(accept_licenses=False)
        self.assertFalse((self.sdk / "platform-tools/adb").exists())

    def test_prepare_requests_missing_jdk_only_without_java_home(self) -> None:
        with mock.patch.dict(os.environ, {"JAVA_HOME": str(self.home / "missing-jdk")}):
            with self.assertRaisesRegex(RuntimeError, "JDK 17 is unavailable"):
                self.prepare()
        self.install_jdk.assert_not_called()
        with (
            mock.patch.object(android_setup, "find_jdk", side_effect=[None, self.jdk]),
            mock.patch.dict(os.environ, {"JAVA_HOME": ""}),
        ):
            self.prepare()
        self.install_jdk.assert_called_once()
        self.assertEqual(self.install_jdk.call_args.args[0], 17)

    def test_installer_forwards_the_active_http_proxy_to_sdkmanager(self) -> None:
        with mock.patch.dict(os.environ, {"https_proxy": "http://127.0.0.1:8800"}):
            self.prepare()
        self.assertEqual((self.sdk / "sdkmanager-options").read_text().splitlines(), [
            "--proxy=http", "--proxy_host=127.0.0.1", "--proxy_port=8800",
        ])

    def test_optional_studio_installs_and_reuses_its_launchers(self) -> None:
        self.prepare()
        launcher = self.home / ".local/bin/android-studio"
        self.assertFalse(launcher.exists())
        self.prepare(studio=True)
        self.prepare(studio=True, accept_licenses=False)
        self.assertEqual(self.download.call_count, 2)
        self.assertEqual(launcher.resolve(), self.home / ".local/opt/android-studio/bin/studio.sh")
        desktop = self.home / ".local/share/applications/android-studio.desktop"
        self.assertIn(f'Exec="{launcher.resolve()}"', desktop.read_text())

    def test_checksum_failure_leaves_archive_unpublished(self) -> None:
        self.download.side_effect = lambda _url, path: path.write_bytes(b"incorrect archive")
        with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
            self.prepare()
        self.assertFalse((self.sdk / "cmdline-tools/latest").exists())

    def test_conflicting_sdk_locations_fail_before_installation(self) -> None:
        with mock.patch.dict(os.environ, {"ANDROID_SDK_ROOT": str(self.home / "other-sdk")}):
            with self.assertRaisesRegex(ValueError, "Conflicting Android SDK locations"):
                self.prepare()
        self.download.assert_not_called()
        (self.project / "local.properties").write_text(f"sdk.dir={self.sdk}\n", encoding="utf-8")
        self.assertEqual(sdk_directory(self.project, self.home, {}), self.sdk)
