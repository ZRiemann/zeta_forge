"""Source, graph and pkg-config boundaries for Forge's shared Abseil."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "common"))

from zeta_forge import conan_abseil
from zeta_forge.conan_policy import ABSEIL_REFERENCE, resolve_policy
from zeta_forge.config import load_repo_config


class AbseilTests(unittest.TestCase):
    def test_only_deps_forces_the_grpc_source_package(self):
        reference = f"{ABSEIL_REFERENCE}#revision"
        policy = resolve_policy("deps", {}, "boost/1.91.0", abseil_reference=reference)
        self.assertIn(reference, policy.requires)
        self.assertIn("abseil", policy.forced)
        self.assertFalse(policy.default_options["abseil/*:shared"])
        for target in ("folly", "hpx"):
            self.assertNotIn(ABSEIL_REFERENCE, resolve_policy(target, {}, "boost/1.91.0").requires)

    def test_graph_requires_matching_clickhouse_edge_and_configuration(self):
        reference = f"{ABSEIL_REFERENCE}#recipe"
        for kind in ("Debug", "Release"):
            common = {"context": "host", "settings": {"build_type": kind}}
            package = {**common, "ref": reference}
            client = {**common, "ref": "clickhouse-cpp/2.6.1#recipe", "requires": [("host", reference)]}
            conan_abseil.verify_resolution([package, client], kind, reference)
            for invalid in (
                [package, {**client, "requires": []}],
                [package, client, {**package, "ref": "abseil/20260107.1"}],
                [{**package, "settings": {"build_type": "Other"}}, client],
                [{**package, "ref": f"{ABSEIL_REFERENCE}#other"}, client],
            ):
                with self.assertRaisesRegex(RuntimeError, "one Forge Abseil"):
                    conan_abseil.verify_resolution(invalid, kind, reference)

    def test_source_must_match_the_grpc_gitlink_and_lts_version(self):
        config = load_repo_config(ROOT / "zbuild.py")
        with tempfile.TemporaryDirectory() as directory:
            grpc = Path(directory)
            (grpc / conan_abseil.SUBMODULE / ".git").mkdir(parents=True)
            config.source_dirs["ZETA_GRPC_SRC_DIR"] = grpc
            with patch("zeta_forge.conan_abseil.run_command") as run:
                run.return_value.stdout = "160000 commit abc123 third_party/abseil-cpp"
                run.return_value.returncode = 0
                with self.assertRaisesRegex(RuntimeError, "Expected Abseil"):
                    conan_abseil.source_revision(config)
                self.assertIn("abc123:absl/base/config.h", run.call_args.args[0])

    def test_pkgconfig_follows_selected_binary_after_cache_relocation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for profile in ("Release", "Debug"):
                folder = root / "packages" / profile
                (root / f"absl-{profile.lower()}-test-data.cmake").write_text(
                    f'set(abseil_PACKAGE_FOLDER_{profile.upper()} "{folder}")\n'
                )
                for name in ("include/absl/base/config.h", "lib/libabsl_int128.a", "lib/libabsl_strings.a"):
                    path = folder / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
                with self.assertRaisesRegex(RuntimeError, "Missing Forge Abseil"):
                    conan_abseil.install_pkgconfig(root, root / profile, profile)
                configs = folder / "lib/pkgconfig"
                configs.mkdir()
                for name in ("strings", "int128"):
                    (configs / f"absl_{name}.pc").write_text("prefix=/old\nlibdir=/old/lib\nincludedir=/old/inc\n")
                conan_abseil.install_pkgconfig(root, root / profile, profile)
                self.assertEqual(
                    (root / profile / "lib/pkgconfig/absl_strings.pc").read_text(),
                    f"prefix={folder}\nlibdir={folder}/lib\nincludedir={folder}/include\n",
                )
