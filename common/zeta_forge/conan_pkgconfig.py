"""Export profile-specific pkg-config names for Forge's Conan TLS packages."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from .conan_openssl import _cmake_value


def write_tls_pkgconfig(generators: Path, prefix: Path, profile: str) -> None:
    destination = prefix / "lib" / "pkgconfig"
    destination.mkdir(parents=True, exist_ok=True)
    for package, recipe, archives in (
        ("ZLIB", "zlib", ("libz.a",)),
        ("OpenSSL", "openssl", ("libssl.a", "libcrypto.a")),
    ):
        suffix = profile.lower()
        candidates = list(generators.glob(f"{package}-{suffix}-*-data.cmake"))
        if len(candidates) != 1:
            raise RuntimeError(f"Expected one Conan {package} {profile} data file in {generators}")
        data = candidates[0]
        folder = Path(_cmake_value(data, f"{recipe}_PACKAGE_FOLDER_{profile.upper()}"))
        version = _cmake_value(generators / f"{package}ConfigVersion.cmake", "PACKAGE_VERSION")
        libraries = [folder / "lib" / archive for archive in archives]
        if not folder.is_absolute() or any(not library.is_file() for library in libraries):
            raise RuntimeError(f"Missing static Conan {package} libraries in {folder}")
        cmake_data = data.read_text(encoding="utf-8")
        match = re.search(
            rf"^set\({recipe}_SYSTEM_LIBS_{profile.upper()} ([^\n]*)\)$",
            cmake_data, re.MULTILINE,
        )
        if match is None:
            raise RuntimeError(f"Missing Conan {package} system libraries in {data}")
        system_flags = " ".join(
            f"-l{lib}" for value in shlex.split(match[1]) for lib in value.split(";") if lib
        )
        requires = (
            f"Requires.private: zeta-forge-zlib-{suffix}\n"
            if recipe == "openssl" and "ZLIB::ZLIB" in cmake_data else ""
        )
        library_flags = " ".join(shlex.quote(str(path)) for path in libraries)
        (destination / f"zeta-forge-{recipe}-{suffix}.pc").write_text(
            f"Name: Forge Conan {package} ({profile})\n"
            f"Description: Static {package} selected by Forge\n"
            f"Version: {version}\n{requires}"
            f"Libs: {library_flags}\nLibs.private: {system_flags}\n"
            f"Cflags: -I{shlex.quote(str(folder / 'include'))}\n",
            encoding="utf-8",
        )
