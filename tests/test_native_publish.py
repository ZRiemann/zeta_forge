"""Filesystem-only checks for staged publication and journal recovery."""

from __future__ import annotations

import errno
import os
import shutil
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "common"))

from zeta_forge import native_transaction as tx
from zeta_forge.native_artifacts import RECEIPT_NAME, make_receipt
from zeta_forge.native_publish import compatible_package, publish
from zeta_forge.state_io import write_json, writer_lock


class NativePublishTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.prefix = self.root / "Release"
        self.state = self.prefix / tx.STATE_PATH

    def stage(self, target: str, files: dict[str, bytes], profile: str = "release") -> tuple[str, str, Path]:
        stage = self.root / "build" / "staging" / profile / target
        if stage.exists():
            shutil.rmtree(stage)
        for relative, data in files.items():
            path = stage / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data.replace(b"<stage>", str(stage).encode()))
        write_json(stage / RECEIPT_NAME, make_receipt(
            stage, target, profile, sources=[], conan=None, references=[], dependencies={},
        ))
        return target, profile, stage

    def install(self, *stages: tuple[str, str, Path]) -> None:
        publish(self.prefix, self.root, stages)

    @unittest.skipUnless(os.name == "posix", "POSIX modes")
    def test_mode_only_update_changes_executable_and_index(self) -> None:
        stage = self.stage("nng", {"bin/tool": b"tool"})
        self.install(stage)
        path = self.prefix / "bin/tool"
        (stage[2] / "bin/tool").chmod(0o751)
        write_json(stage[2] / RECEIPT_NAME, make_receipt(
            stage[2], "nng", "release", sources=[], conan=None, references=[], dependencies={},
        ))
        self.install(stage)
        self.assertEqual(path.stat().st_mode & 0o777, 0o751)
        index = tx.ownership_index(self.prefix)
        self.assertEqual(index["owners"]["release:nng"]["files"]["bin/tool"], tx.file_identity(path))
        self.install(stage)
        self.assertEqual(tx.ownership_index(self.prefix), index)
        self.install(self.stage("nng", {"bin/tool": b"tool"}))
        self.assertEqual(path.stat().st_mode & 0o777, (stage[2] / "bin/tool").stat().st_mode & 0o777)
        path.chmod(0o700)
        with self.assertRaisesRegex(RuntimeError, "conflict"):
            self.install(stage)
        self.assertEqual(path.stat().st_mode & 0o777, 0o700)

    @unittest.skipUnless(os.name == "posix", "POSIX modes")
    def test_shared_file_modes_must_agree(self) -> None:
        first = self.stage("nng", {"bin/tool": b"tool"})
        self.install(first)
        other = self.stage("grpc", {"bin/tool": b"tool"})
        (other[2] / "bin/tool").chmod(0o755)
        write_json(other[2] / RECEIPT_NAME, make_receipt(
            other[2], "grpc", "release", sources=[], conan=None, references=[], dependencies={},
        ))
        with self.assertRaisesRegex(RuntimeError, "Conflicting native owners"):
            self.install(other)

    def test_reject_mixed_prefix_and_ownership(self) -> None:
        stage = self.stage("nng", {"lib/a": b"debug"}, "debug")
        with self.assertRaisesRegex(RuntimeError, "profile mismatch"):
            self.install(stage)
        debug = self.root / "Debug"
        publish(debug, self.root, (stage,))
        self.state.mkdir(parents=True)
        shutil.copy2(debug / tx.STATE_PATH / "owners.json", self.state)
        with self.assertRaisesRegex(RuntimeError, "owner profile mismatch"):
            self.install(self.stage("nng", {"lib/a": b"release"}))
        self.assertFalse((self.prefix / "lib/a").exists())
        self.assertEqual((debug / "lib/a").read_bytes(), b"debug")

    def test_corrupt_state_names_its_own_artifact(self) -> None:
        stage = self.stage("nng", {"lib/a": b"new"})
        receipt = stage[2] / RECEIPT_NAME
        receipt.write_bytes(b"broken")
        with self.assertRaisesRegex(RuntimeError, r"native build receipt.*\.zeta-build-complete"):
            self.install(stage)
        self.assertFalse((self.prefix / "lib/a").exists())

        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "owners.json").write_bytes(b"[]")
        with self.assertRaisesRegex(RuntimeError, r"native ownership index.*owners\.json"):
            tx.ownership_index(self.prefix)
        (self.state / "owners.json").unlink()

        pending = self.state / "pending"
        pending.mkdir()
        (pending / "journal.json").write_bytes(b"\xff")
        with self.assertRaisesRegex(RuntimeError, r"native publication journal.*journal\.json"):
            tx.recover_transaction(self.prefix, self.state)
        self.assertTrue(pending.exists())

    def test_legacy_conflict_does_not_write_and_identical_file_is_adopted(self) -> None:
        existing = self.prefix / "lib/a"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"legacy")
        stage = self.stage("nng", {"lib/a": b"new", "lib/b": b"added"})
        with self.assertRaisesRegex(RuntimeError, "Native publication conflict"):
            self.install(stage)
        self.assertEqual(existing.read_bytes(), b"legacy")
        self.assertFalse((self.prefix / "lib/b").exists())
        self.assertFalse((self.state / "owners.json").exists())
        existing.write_bytes(b"new")
        self.install(stage)
        self.assertIn("release:nng", tx.ownership_index(self.prefix)["owners"])

    def test_shared_owner_and_obsolete_tampered_files(self) -> None:
        self.install(
            self.stage("grpc", {"lib/shared": b"same"}),
            self.stage("nng", {"lib/shared": b"same", "lib/obsolete": b"owned", "lib/changed": b"owned"}),
        )
        (self.prefix / "lib/changed").write_bytes(b"user")
        with self.assertRaisesRegex(RuntimeError, "Conflicting native owners"):
            self.install(self.stage("nng", {"lib/shared": b"conflict"}))
        self.install(self.stage("nng", {"lib/new": b"new"}))
        self.assertEqual((self.prefix / "lib/shared").read_bytes(), b"same")
        self.assertFalse((self.prefix / "lib/obsolete").exists())
        self.assertEqual((self.prefix / "lib/changed").read_bytes(), b"user")

    def test_reject_wrong_profile_before_touching_prefix(self) -> None:
        self.install(self.stage("nng", {"lib/a": b"release"}))
        with self.assertRaisesRegex(RuntimeError, "profile mismatch"):
            self.install(self.stage("nng", {"lib/a": b"debug"}, "debug"))

    def test_relocation_and_unresolved_staging_reference(self) -> None:
        path = "lib/pkgconfig/nng.pc"
        self.install(self.stage("nng", {path: b"prefix=<stage>\n"}))
        self.assertEqual((self.prefix / path).read_text(), f"prefix={self.prefix}\n")
        unknown = self.root / "build" / "staging" / "release" / "other"
        bad = self.stage("nng", {path: f"prefix={unknown}\n".encode()})
        with self.assertRaisesRegex(RuntimeError, "Unresolved Forge"):
            self.install(bad)
        self.assertEqual((self.prefix / path).read_text(), f"prefix={self.prefix}\n")

    def test_hpx_build_tree_settings_are_removed_without_allowing_other_paths(self) -> None:
        build = self.root / "builder" / "hpx" / "build" / "Release"
        cache = "lib/cmake/HPX/HPXCacheVariables.cmake"
        config = "lib/cmake/HPX/HPXConfig.cmake"
        files = {
            cache: f"set(HPX_BINARY_DIR {build})\nset(HPX_WITH_FETCH_STDEXEC ON)\n".encode(),
            config: (
                'include("HPXStdexecTarget.cmake")\n'
                f'  set(Stdexec_ROOT "{build}/_deps/stdexec-src")\n'
            ).encode(),
        }
        stage = self.stage("hpx", files)
        self.install(stage)
        self.assertEqual((self.prefix / cache).read_text(), "set(HPX_WITH_FETCH_STDEXEC ON)\n")
        self.assertEqual((self.prefix / config).read_text(), 'include("HPXStdexecTarget.cmake")\n')
        self.assertEqual((stage[2] / config).read_bytes(), files[config])

        files[config] += f'set(UNKNOWN_BUILD_PATH "{build}/include")\n'.encode()
        with self.assertRaisesRegex(RuntimeError, f"Unresolved Forge.*{config}"):
            self.install(self.stage("hpx", files))

    def test_hpx_stage_without_its_conan_configs_must_be_restaged(self) -> None:
        stage = self.stage("hpx", {"lib/cmake/HPX/HPXConfig.cmake": b"# Legacy HPX export\n"})
        write_json(stage[2] / RECEIPT_NAME, make_receipt(
            stage[2], "hpx", "release", sources=[], conan={"graph": []}, references=[], dependencies={},
        ))
        with self.assertRaisesRegex(RuntimeError, "HPX stage lacks its exported Conan package configurations"):
            self.install(stage)
        self.assertFalse((self.prefix / "lib/cmake/HPX/HPXConfig.cmake").exists())

    def test_install_rolls_back_before_and_during_receipt_commit(self) -> None:
        for failure_path in ("lib/a", "share/zeta_forge/native/owners.json"):
            with self.subTest(failure_path=failure_path):
                old = self.stage("nng", {"lib/a": b"old", "lib/b": b"removed"})
                self.install(old)
                original_index = tx.ownership_index(self.prefix)
                replacement = self.stage("nng", {"lib/a": b"new", "lib/c": b"added"})
                replace_entry = tx.replace_entry
                failed = False

                def fail(source, destination, failure_path=failure_path, replace_entry=replace_entry):
                    nonlocal failed
                    if destination == self.prefix / failure_path and not failed:
                        failed = True
                        if failure_path == "lib/a":
                            replace_entry(source, destination)
                        raise OSError("injected publication failure")
                    replace_entry(source, destination)

                with (
                    mock.patch.object(tx, "replace_entry", side_effect=fail),
                    self.assertRaisesRegex(OSError, "injected"),
                ):
                    self.install(replacement)
                self.assertEqual(tx.ownership_index(self.prefix), original_index)
                self.assertEqual((self.prefix / "lib/a").read_bytes(), b"old")
                self.assertEqual((self.prefix / "lib/b").read_bytes(), b"removed")
                self.assertFalse((self.prefix / "lib/c").exists())
                self.assertFalse((self.state / "pending").exists())

    def test_batch_persists_payload_before_index_and_skips_identical_reinstall(self) -> None:
        files = {f"include/nng/{n}.h": b"header" for n in range(32)}
        stage = self.stage("nng", files)
        events = []
        sync = tx.sync_directory
        move = tx.replace_entry

        def track_sync(directory):
            sync(directory)
            events.append(directory)

        def track_move(source, destination):
            move(source, destination)
            events.append(destination)

        with (
            mock.patch.object(tx, "sync_directory", side_effect=track_sync),
            mock.patch.object(tx, "replace_entry", side_effect=track_move),
            mock.patch.object(tx, "copy_entry", wraps=tx.copy_entry) as copy,
        ):
            self.install(stage)
        self.assertEqual(copy.call_count, len(files))
        self.assertFalse((stage[2] / "include/nng/0.h").samefile(self.prefix / "include/nng/0.h"))
        committed = events.index(self.state / "owners.json")
        leaf = self.prefix / "include/nng"
        self.assertEqual(events.count(leaf), 1)
        self.assertLess(events.index(leaf / "0.h"), events.index(leaf))
        self.assertLess(events.index(leaf), events.index(leaf.parent))
        self.assertLess(events.index(leaf.parent), committed)
        self.assertIn(self.state, events[committed + 1:])
        previous = tx.ownership_index(self.prefix)
        with (
            mock.patch.object(tx, "copy_entry", side_effect=AssertionError),
            mock.patch.object(os, "fsync", side_effect=AssertionError),
            mock.patch.object(tx, "prepare_transaction", side_effect=AssertionError),
        ):
            self.install(stage)
        self.assertEqual(tx.ownership_index(self.prefix), previous)
        (leaf / "0.h").write_bytes(b"user")
        with self.assertRaisesRegex(RuntimeError, "conflict"):
            self.install(stage)

    def test_receipt_only_change_commits_without_copying_relocated_metadata(self) -> None:
        stage = self.stage("nng", {"lib/nng.pc": b"prefix=<stage>\n"})
        self.install(stage)
        before = tx.ownership_index(self.prefix)
        receipt = make_receipt(stage[2], "nng", "release", sources=[{"revision": "next"}],
                               conan=None, references=[], dependencies={})
        write_json(stage[2] / RECEIPT_NAME, receipt)
        with mock.patch.object(tx, "copy_entry", side_effect=AssertionError):
            self.install(stage)
        after = tx.ownership_index(self.prefix)
        self.assertNotEqual(before["transaction"], after["transaction"])
        self.assertEqual(after["owners"]["release:nng"]["source_receipt_digest"], receipt["build_id"])
        with mock.patch.object(tx, "prepare_transaction", side_effect=AssertionError):
            self.install(stage)

    def test_sync_failure_during_first_install_and_retry_after_failed_rollback(self) -> None:
        stage = self.stage("nng", {"include/nested/a": b"new", "lib/data": b"new"})
        sync = tx.sync_directory

        def fail(directory):
            if directory in {self.prefix / "lib", self.prefix} and (self.state / "pending").exists():
                raise OSError(errno.ENOSPC, "disk full")
            sync(directory)

        with (
            mock.patch.object(tx, "sync_directory", side_effect=fail),
            self.assertRaisesRegex(RuntimeError, "Journal retained"),
        ):
            self.install(stage)
        self.assertTrue((self.state / "pending/journal.json").is_file())
        tx.recover_transaction(self.prefix, self.state)
        tx.recover_transaction(self.prefix, self.state)
        self.assertFalse((self.prefix / "include").exists())
        self.assertFalse((self.prefix / "lib").exists())
        self.assertFalse((self.state / "owners.json").exists())

    def test_commit_sync_failure_retains_journal_and_detects_unknown_contents(self) -> None:
        self.install(self.stage("nng", {"lib/a": b"old"}))
        stage = self.stage("nng", {"lib/a": b"new"})
        sync = tx.sync_directory
        pending = self.state / "pending"

        def fail(directory):
            if directory == self.state and pending.exists() and not (pending / "owners.json").exists():
                raise OSError(errno.EIO, "commit sync")
            sync(directory)

        with (
            mock.patch.object(tx, "sync_directory", side_effect=fail),
            self.assertRaisesRegex(OSError, "commit sync"),
        ):
            self.install(stage)
        self.assertEqual((pending / "old/lib/a").read_bytes(), b"old")
        path = self.prefix / "lib/a"
        self.assertEqual(path.read_bytes(), b"new")
        path.write_bytes(b"user")
        with self.assertRaisesRegex(RuntimeError, "destination changed"):
            tx.recover_transaction(self.prefix, self.state)
        self.assertEqual(path.read_bytes(), b"user")
        self.assertTrue((pending / "journal.json").is_file())
        path.write_bytes(b"new")
        self.install(stage)
        self.assertFalse(pending.exists())
        self.assertEqual(path.read_bytes(), b"new")

    def test_invalid_candidate_and_failed_file_sync_leave_installation_intact(self) -> None:
        self.install(self.stage("nng", {"lib/a": b"old"}))
        previous = tx.ownership_index(self.prefix)
        stage = self.stage("nng", {"lib/a": b"new"})
        copy = tx.copy_entry

        def damage(source, destination):
            copy(source, destination)
            if source.is_relative_to(stage[2]):
                destination.write_bytes(b"damaged")

        with (
            mock.patch.object(tx, "copy_entry", side_effect=damage),
            self.assertRaisesRegex(RuntimeError, "changed during snapshot"),
        ):
            self.install(stage)
        with (
            mock.patch.object(os, "fsync", side_effect=OSError(errno.ENOSPC, "disk full")),
            self.assertRaisesRegex(OSError, "disk full"),
        ):
            self.install(stage)
        self.assertEqual(tx.ownership_index(self.prefix), previous)
        self.assertEqual((self.prefix / "lib/a").read_bytes(), b"old")
        self.assertFalse((self.state / "pending").exists())

    def test_recovery_uses_receipt_commit_as_transaction_boundary(self) -> None:
        stage = self.stage("nng", {"lib/a": b"old"})
        for committed in (False, True):
            with self.subTest(committed=committed):
                self.install(stage)
                path = self.prefix / "lib/a"
                candidate = self.root / "candidate"
                candidate.write_bytes(b"new")
                journal = self.state / "pending"
                journal.mkdir()
                index = tx.ownership_index(self.prefix)
                index["transaction"] = uuid.uuid4().hex
                index["owners"]["release:nng"]["files"]["lib/a"] = tx.file_identity(candidate)
                tx.prepare_transaction(
                    self.prefix, journal,
                    {"lib/a": (tx.file_identity(path), tx.file_identity(candidate), candidate)},
                    index,
                )
                if committed:
                    tx.apply_transaction(self.prefix, self.state, journal)
                else:
                    tx.replace_entry(journal / "new/lib/a", path)
                tx.recover_transaction(self.prefix, self.state)
                self.assertEqual(path.read_bytes(), b"new" if committed else b"old")
                self.assertFalse(journal.exists())

    def test_prefix_writer_lock_serializes_publication(self) -> None:
        stage = self.stage("nng", {"lib/a": b"data"})
        started = threading.Event()
        finished = threading.Event()
        errors = []

        def worker():
            started.set()
            try:
                self.install(stage)
            except (OSError, RuntimeError) as error:
                errors.append(error)
            finally:
                finished.set()

        with writer_lock(self.state / "writer.lock"):
            thread = threading.Thread(target=worker)
            thread.start()
            self.assertTrue(started.wait(2))
            self.assertFalse(finished.wait(0.1))
            self.assertFalse((self.prefix / "lib/a").exists())
        thread.join(2)
        self.assertTrue(finished.is_set())
        self.assertEqual(errors, [])

    def test_folly_boost_override_preserves_other_abi_inputs(self) -> None:
        base = {
            "ref": "boost/1.91.0#recipe",
            "settings": {"compiler.version": "15"},
            "options": {"zlib": "True", "shared": "False"},
            "package_id": "base",
            "package_revision": "one",
        }
        folly = {**base, "options": {"zlib": "False", "shared": "False"}, "package_id": "folly"}
        self.assertTrue(compatible_package("boost", base, folly, {"deps", "folly"}))
        changed = {**folly, "options": {"zlib": "False", "shared": "True"}}
        self.assertFalse(compatible_package("boost", base, changed, {"deps", "folly"}))


if __name__ == "__main__":
    unittest.main()
