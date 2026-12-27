"""Durable per-file application and recovery for native publication."""

from __future__ import annotations

import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from .build_log import log
from .build_ops import validate_generated_path
from .state_io import digest_json, file_digest, read_json, write_json, writer_lock

STATE_PATH = PurePosixPath("share/zeta_forge/native")
SCHEMA = 1
JOURNAL_SCHEMA = 2


def require_ready_prefix(prefix: Path) -> None:
    """Read-only callers must never consume a partially applied publication."""
    pending = prefix / STATE_PATH / "pending"
    if pending.exists() or pending.is_symlink():
        raise RuntimeError(
            f"Native publication pending at {pending}. Retry zbuild.py install "
            f"for --profile {prefix.name.lower()} before consuming this prefix"
        )


@contextmanager
def locked_prefix(prefix: Path) -> Iterator[Path]:
    """Recover under the writer lock and keep it through the caller's last write."""
    if not prefix.is_absolute() or prefix.is_symlink() or prefix.name not in ("Release", "Debug"):
        raise RuntimeError(f"Invalid native publication prefix: {prefix}")
    prefix = prefix.resolve()
    state = prefix / STATE_PATH
    validate_generated_path(state / "writer.lock", prefix)
    existing = prefix.parent
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    with writer_lock(state / "writer.lock"):
        if not (state / "owners.json").exists():
            for parent in state.parents:
                sync_directory(parent)
                if parent == existing:
                    break
        recover_transaction(prefix, state)
        yield prefix


def _draft_identity(path: Path, profile: str) -> dict[str, str]:
    return {"kind": "forge-native-draft-v1", "profile": profile, "directory": path.name}


@contextmanager
def publication_draft(prefix: Path) -> Iterator[Path]:
    """Create a private, identifiable workspace while holding the prefix lock."""
    with tempfile.TemporaryDirectory(dir=prefix / STATE_PATH, prefix=".draft-") as directory:
        work = Path(directory)
        write_json(work / "draft.json", _draft_identity(work, prefix.name))
        yield work


def _remove_abandoned_drafts(state: Path, profile: str) -> None:
    for draft in state.glob(".draft-*"):
        marker = draft / "draft.json"
        try:
            if (draft.is_symlink() or not draft.is_dir() or marker.is_symlink()
                    or not marker.is_file() or read_json(marker) != _draft_identity(draft, profile)):
                log("W", f"Keeping unverified native draft at {draft}")
                continue
            shutil.rmtree(draft)
            sync_directory(state)
        except (OSError, RuntimeError) as error:
            log("W", f"Cannot clean native draft at {draft}: {error}")


def public_path(prefix: Path, relative: str) -> Path:
    path = PurePosixPath(relative)
    if (
        not path.parts or path.is_absolute() or path.as_posix() != relative
        or ".." in path.parts or "\\" in relative or path.is_relative_to(STATE_PATH)
    ):
        raise RuntimeError(f"Unsafe native publication path: {relative}")
    current = prefix
    for part in path.parts[:-1]:
        current /= part
        if current.is_symlink() or (current.exists() and not current.is_dir()):
            raise RuntimeError(f"Unsafe native publication parent: {current}")
    return prefix.joinpath(*path.parts)


def file_identity(path: Path) -> dict | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        return {"kind": "symlink", "mode": stat.S_IMODE(mode), "target": os.readlink(path)}
    if stat.S_ISREG(mode):
        return {"kind": "file", "mode": stat.S_IMODE(mode), "sha256": file_digest(path)}
    raise RuntimeError(f"Native publication expected a file or symlink: {path}")


def sync_directory(path: Path) -> None:
    if os.name != "nt":
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def sync_directories(directories: set[Path], *, missing: set[Path] | None = None) -> None:
    # A rollback can remove parents absent before the transaction. Do not
    # suppress other errors such as failed directory reads or syncs.
    for directory in sorted(directories, key=lambda path: (-len(path.parts), path)):
        try:
            sync_directory(directory)
        except FileNotFoundError:
            if missing is None or directory not in missing:
                raise


def sync_tree(path: Path) -> None:
    def fail(error: OSError) -> None:
        raise error

    for root, _, files in os.walk(path, topdown=False, onerror=fail):
        directory = Path(root)
        for name in files:
            file = directory / name
            if not file.is_symlink():
                with file.open("rb") as stream:
                    os.fsync(stream.fileno())
        sync_directory(directory)


def copy_entry(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_symlink():
        destination.symlink_to(os.readlink(source))
    else:
        shutil.copy2(source, destination)


def replace_entry(source: Path, destination: Path) -> None:
    """Move an already durable file. The caller syncs both directories."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.replace(destination)


def ownership_index(prefix: Path) -> dict:
    index = prefix / STATE_PATH / "owners.json"
    try:
        mode = index.lstat().st_mode
    except FileNotFoundError:
        return {"schema": SCHEMA, "transaction": None, "owners": {}}
    if not stat.S_ISREG(mode):
        raise RuntimeError(f"Unsafe native ownership index: {index}")
    data = read_json(index, artifact="native ownership index")
    if (
        data.get("schema") != SCHEMA or not isinstance(data.get("owners"), dict)
        or not isinstance(data.get("transaction"), str)
        or not re.fullmatch(r"[a-f0-9]{32}", data["transaction"])
    ):
        raise RuntimeError(f"Unsupported native ownership index: {index}")
    for key, owner in data["owners"].items():
        if (
            not isinstance(owner, dict) or key != f"{owner.get('profile')}:{owner.get('target')}"
            or not isinstance(owner.get("artifact_id"), str)
            or any(not isinstance(owner.get(field), dict) for field in (
                "dependencies", "link_packages", "files",
            ))
            or any(not isinstance(identity, dict) for identity in owner["files"].values())
        ):
            raise RuntimeError(f"Malformed native ownership entry {key} at {index}")
        if owner["profile"] != prefix.name.lower():
            raise RuntimeError(f"Native owner profile mismatch at {prefix}: {key}")
    return data


def prepare_transaction(
    prefix: Path,
    work: Path,
    changes: dict[str, tuple[dict | None, dict | None, Path | bytes | None]],
    index: dict,
    *,
    previous: dict | None = None,
) -> None:
    if previous is None:
        previous = ownership_index(prefix)
    operations = []
    missing_dirs = set()
    for relative, (old, new, source) in sorted(changes.items()):
        destination = public_path(prefix, relative)
        if old is not None:
            backup = work / "old" / relative
            copy_entry(destination, backup)
            if file_identity(backup) != old:
                raise RuntimeError(f"Native publication backup changed: {backup}")
        if new is not None:
            if source is None:
                raise RuntimeError(f"Missing native publication candidate: {relative}")
            # Write directly into the private draft. Nothing else needs a copy.
            candidate = work / "new" / relative
            if isinstance(source, bytes):
                candidate.parent.mkdir(parents=True, exist_ok=True)
                candidate.write_bytes(source)
                candidate.chmod(new["mode"])
            else:
                copy_entry(source, candidate)
            if file_identity(candidate) != new:
                raise RuntimeError(f"Native stage artifact changed during snapshot: {relative}")
            for parent in destination.parents:
                if parent == prefix:
                    break
                if not parent.exists():
                    missing_dirs.add(parent.relative_to(prefix).as_posix())
        operations.append({"path": relative, "old": old, "new": new})
    write_json(work / "owners.json", index)
    write_json(work / "journal.json", {
        "schema": JOURNAL_SCHEMA,
        "profile": prefix.name,
        "transaction": index["transaction"],
        "previous_digest": digest_json(previous),
        "next_digest": digest_json(index),
        "operations": operations,
        "missing_dirs": sorted(missing_dirs, key=lambda path: (path.count("/"), path)),
    })
    sync_tree(work)


def apply_transaction(prefix: Path, state: Path, pending: Path) -> None:
    journal = read_json(pending / "journal.json", artifact="native publication journal")
    dirty = {public_path(prefix, name).parent for name in journal["missing_dirs"]}
    for operation in journal["operations"]:
        relative = operation["path"]
        destination = public_path(prefix, relative)
        if file_identity(destination) != operation["old"]:
            raise RuntimeError(f"Native publication destination changed: {destination}")
        if operation["new"] is None:
            destination.unlink()
        else:
            candidate = pending / "new" / relative
            if file_identity(candidate) != operation["new"]:
                raise RuntimeError(f"Native publication candidate changed: {candidate}")
            replace_entry(candidate, destination)
            dirty.add(candidate.parent)
        dirty.add(destination.parent)
    # No owner can commit until every payload rename and deletion is durable.
    sync_directories(dirty)
    replace_entry(pending / "owners.json", state / "owners.json")
    sync_directory(state)
    sync_directory(pending)


def rollback(prefix: Path, pending: Path, journal: dict) -> None:
    dirty = set()
    for operation in reversed(journal["operations"]):
        relative = operation["path"]
        destination = public_path(prefix, relative)
        # A previous rollback may have crashed after rename but before fsync.
        dirty.add(destination.parent)
        actual = file_identity(destination)
        if actual == operation["old"]:
            continue
        if actual != operation["new"]:
            raise RuntimeError(f"Native publication destination changed during recovery: {destination}")
        if operation["old"] is None:
            destination.unlink()
            continue
        backup = pending / "old" / relative
        if file_identity(backup) != operation["old"]:
            raise RuntimeError(f"Native publication backup changed: {backup}")
        restored = pending / "restore" / relative
        restored.unlink(missing_ok=True)
        copy_entry(backup, restored)
        if not restored.is_symlink():
            with restored.open("rb") as stream:
                os.fsync(stream.fileno())
        replace_entry(restored, destination)
        dirty.add(restored.parent)
    missing_dirs = set()
    for relative in reversed(journal["missing_dirs"]):
        directory = public_path(prefix, relative)
        missing_dirs.add(directory)
        if directory.is_dir() and not directory.is_symlink() and not any(directory.iterdir()):
            directory.rmdir()
        dirty.add(directory.parent)
    sync_directories(dirty, missing=missing_dirs)


def retire_transaction(state: Path, transaction_id: str) -> None:
    retired = state / f".retired-{transaction_id}"
    (state / "pending").rename(retired)
    sync_directory(state)
    _remove_retired(retired)


def _remove_retired(retired: Path) -> None:
    try:
        shutil.rmtree(retired)
    except OSError:
        log("W", f"Native publication completed; retired transaction remains at {retired}")


def _retry_retirement(state: Path, profile: str) -> None:
    for retired in state.glob(".retired-*"):
        if not re.fullmatch(r"\.retired-[a-f0-9]{32}", retired.name) or retired.is_symlink():
            continue
        journal = retired / "journal.json"
        if not journal.is_file() or journal.is_symlink():
            continue
        try:
            data = read_json(journal, artifact="retired publication journal")
        except RuntimeError as error:
            log("W", f"Keeping unverified retired transaction: {error}")
            continue
        if data.get("profile") == profile and data.get("transaction") == retired.name.removeprefix(".retired-"):
            # A crash just after rename can leave its parent unsynced.
            sync_directory(state)
            _remove_retired(retired)


def recover_transaction(prefix: Path, state: Path) -> None:
    pending = state / "pending"
    try:
        mode = pending.lstat().st_mode
    except FileNotFoundError:
        _retry_retirement(state, prefix.name)
        _remove_abandoned_drafts(state, prefix.name)
        return
    if not stat.S_ISDIR(mode):
        raise RuntimeError(f"Unsafe native transaction directory: {pending}")
    try:
        journal = read_json(pending / "journal.json", artifact="native publication journal")
        if (
            journal.get("schema") != JOURNAL_SCHEMA
            or journal.get("profile") != prefix.name
            or not isinstance(journal.get("transaction"), str)
            or not re.fullmatch(r"[a-f0-9]{32}", journal["transaction"])
            or not isinstance(journal.get("operations"), list)
            or not isinstance(journal.get("missing_dirs"), list)
        ):
            raise RuntimeError("invalid or legacy native publication journal without verified index identities")
        current = ownership_index(prefix)
        if current["transaction"] == journal["transaction"]:
            if digest_json(current) != journal["next_digest"]:
                raise RuntimeError("committed ownership index changed")
            # A failed commit sync may leave a visible but non-durable index.
            for operation in journal["operations"]:
                relative = operation["path"]
                destination = public_path(prefix, relative)
                if file_identity(destination) != operation["new"]:
                    raise RuntimeError(f"Native publication destination changed during recovery: {destination}")
            sync_directory(state)
            sync_directory(pending)
        else:
            if digest_json(current) != journal["previous_digest"]:
                raise RuntimeError("previous ownership index missing or changed")
            candidate = read_json(pending / "owners.json", artifact="pending ownership index")
            if (candidate.get("transaction") != journal["transaction"]
                    or digest_json(candidate) != journal["next_digest"]):
                raise RuntimeError("ambiguous native publication transaction")
            rollback(prefix, pending, journal)
    except (OSError, RuntimeError, TypeError, ValueError, KeyError) as error:
        raise RuntimeError(f"Native publication recovery failed. Journal retained at {pending}: {error}") from error
    retire_transaction(state, journal["transaction"])
    _remove_abandoned_drafts(state, prefix.name)
