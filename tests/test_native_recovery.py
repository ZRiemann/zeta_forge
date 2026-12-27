"""Interrupt a real publisher with no stack unwinding, then reopen its journal."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "common"))

from zeta_forge import native_transaction as tx
from zeta_forge.native_artifacts import RECEIPT_NAME, inventory, make_receipt
from zeta_forge.native_publish import publish
from zeta_forge.state_io import write_json, writer_lock

STOPPED = 73


def interrupt(root: Path, point: str) -> None:
    """Child only. Stop before or after a real operation, bypassing exception cleanup."""
    prefix = root / "Release"
    state = prefix / tx.STATE_PATH
    pending = state / "pending"
    sync = tx.sync_directory
    move = tx.replace_entry
    retire = tx.retire_transaction

    def stop(name: str) -> None:
        if name == point:
            os._exit(STOPPED)

    def sync_at(path: Path) -> None:
        if path == state and any(state.glob(".retired-*")):
            stop("retire_renamed")
        if path.name.startswith(".draft-"):
            stop("before_prepared")
        if path == state and (pending / "owners.json").exists():
            sync(path)
            stop("prepared")
            return
        if path == prefix / "lib":
            stop("before_directory_sync")
        sync(path)
        if path == pending:
            stop("commit_synced")

    def move_at(source: Path, destination: Path) -> None:
        if destination == state / "owners.json":
            stop("before_index")
        move(source, destination)
        if destination == state / "owners.json":
            stop("after_index")
        if source.is_relative_to(pending / "restore"):
            stop("rollback")
        if destination == prefix / "lib/a":
            stop("partial")

    def retire_at(directory: Path, transaction_id: str) -> None:
        stop("before_retire")
        retire(directory, transaction_id)
        stop("retired")

    with (
        mock.patch.object(tx, "sync_directory", sync_at),
        mock.patch.object(tx, "replace_entry", move_at),
        mock.patch.object(tx, "retire_transaction", retire_at),
    ):
        if point == "rollback":
            with writer_lock(state / "writer.lock"):
                tx.recover_transaction(prefix, state)
        else:
            publish(prefix, root, (("nng", "release", root / "new"),))


def stage(root: Path, name: str) -> Path:
    tree = root / name
    (tree / "lib").mkdir(parents=True)
    (tree / "lib/a").write_bytes(name.encode())
    (tree / "lib/a").chmod(0o750 if name == "old" else 0o640)
    (tree / "lib" / name).write_bytes(b"version")
    (tree / "lib/current").symlink_to(name)
    if name == "new":
        (tree / "nested/include").mkdir(parents=True)
        (tree / "nested/include/b").write_bytes(b"added")
    write_json(tree / RECEIPT_NAME, make_receipt(
        tree, "nng", "release", sources=[], conan=None, references=[], dependencies={},
    ))
    return tree


def run_child(root: Path, point: str) -> int:
    result = subprocess.run([
        sys.executable, "-B", "-c",
        "from test_native_recovery import interrupt, Path, sys; interrupt(Path(sys.argv[1]), sys.argv[2])",
        str(root), point,
    ], cwd=Path(__file__).parent, check=False, timeout=15)
    return result.returncode


@unittest.skipUnless(os.name == "posix", "POSIX symlinks and modes")
class NativeRecoveryTests(unittest.TestCase):
    def test_unverified_index_preserves_pending_and_payload(self) -> None:
        for replacement in ("missing", "foreign", "same-id"):
            with self.subTest(replacement=replacement), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                prefix = root / "Release"
                state = prefix / tx.STATE_PATH
                old = stage(root, "old")
                stage(root, "new")
                publish(prefix, root, (("nng", "release", old),))
                previous = tx.ownership_index(prefix)
                self.assertEqual(run_child(root, "partial"), STOPPED)
                index = state / "owners.json"
                index.unlink()
                if replacement != "missing":
                    identity = "a" * 32 if replacement == "foreign" else previous["transaction"]
                    write_json(index, {"schema": 1, "transaction": identity, "owners": {}})
                with writer_lock(state / "writer.lock"):
                    with self.assertRaisesRegex(RuntimeError, "retained"):
                        tx.recover_transaction(prefix, state)
                    self.assertEqual((prefix / "lib/a").read_bytes(), b"new")
                    self.assertEqual((state / "pending/old/lib/a").read_bytes(), b"old")
                    write_json(index, previous)
                    tx.recover_transaction(prefix, state)
                    tx.recover_transaction(prefix, state)
                self.assertEqual((prefix / "lib/a").read_bytes(), b"old")

    def test_process_exit_across_transaction_boundaries(self) -> None:
        uncommitted = ("before_prepared", "prepared", "partial", "before_directory_sync", "before_index", "rollback")
        committed = ("after_index", "commit_synced", "before_retire", "retire_renamed", "retired")
        for point in (*uncommitted, *committed):
            with self.subTest(point=point), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                prefix = root / "Release"
                state = prefix / tx.STATE_PATH
                old = stage(root, "old")
                new = stage(root, "new")
                publish(prefix, root, (("nng", "release", old),))
                (prefix / "unmanaged").write_bytes(b"user")
                debug = root / "Debug"
                debug.mkdir()
                (debug / "file").write_bytes(b"debug")
                before = inventory(debug)
                previous = tx.ownership_index(prefix)
                if point == "rollback":
                    self.assertEqual(run_child(root, "before_index"), STOPPED)
                self.assertEqual(run_child(root, point), STOPPED)

                unknown = state / ".draft-user"
                unknown.mkdir()
                (unknown / "keep").touch()
                with writer_lock(state / "writer.lock"):
                    tx.recover_transaction(prefix, state)
                    recovered = inventory(prefix)
                    tx.recover_transaction(prefix, state)
                self.assertEqual(inventory(prefix), recovered)
                self.assertFalse((state / "pending").exists())
                self.assertFalse(any(state.glob(".retired-*")))
                self.assertEqual(list(state.glob(".draft-*")), [unknown])
                self.assertTrue((unknown / "keep").exists())
                expected = new if point in committed else old
                payload = [e for e in recovered if e["path"].split("/")[0] not in {"share", "unmanaged"}]
                self.assertEqual(payload, inventory(expected))
                index = tx.ownership_index(prefix)
                if point in uncommitted:
                    self.assertEqual(index, previous)
                else:
                    self.assertNotEqual(index["transaction"], previous["transaction"])
                files = index["owners"]["release:nng"]["files"]
                self.assertEqual(files, {e["path"]: tx.file_identity(prefix / e["path"])
                                         for e in payload if e["kind"] != "directory"})
                self.assertEqual((prefix / "unmanaged").read_bytes(), b"user")
                self.assertEqual(inventory(debug), before)
