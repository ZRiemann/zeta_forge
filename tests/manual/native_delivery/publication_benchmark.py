"""Compare install-only runs against a saved pair of pre-change Forge modules."""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
MODULES = ("native_publish.py", "native_transaction.py")
TARGETS = ("deps", "grpc", "hpx", "folly", "nng")


def measure() -> None:
    """Run inside bubblewrap with the selected publisher and private install root."""
    sys.path[:0] = [str(ROOT / "common"), str(ROOT)]
    from zeta_forge import native_transaction as tx

    import zbuild

    prefix = Path(os.environ["ZETA_INSTALL_ROOT"]) / sys.argv[-1].capitalize()
    previous = tx.ownership_index(prefix)["transaction"]
    directories = 0
    apply = tx.apply_transaction
    sync = tx.sync_directory

    def count(directory: Path) -> None:
        nonlocal directories
        directories += 1
        sync(directory)

    def instrument(*args, **kwargs):
        with patch.object(tx, "sync_directory", count):
            apply(*args, **kwargs)

    with patch.object(tx, "apply_transaction", instrument):
        start = time.monotonic()
        result = zbuild.cli(zbuild.project(ROOT / "zbuild.py"))
        elapsed = time.monotonic() - start
    if result:
        raise SystemExit(result)
    index = tx.ownership_index(prefix)
    if not index["transaction"] or len(index["owners"]) != len(sys.argv) - 4:
        raise RuntimeError("Missing installed owners")
    print(json.dumps({"seconds": elapsed, "apply_dirs": directories,
                      "same_id": previous == index["transaction"]}))


def run(args: argparse.Namespace, baseline: bool, output: Path, targets: tuple[str, ...]) -> dict:
    build = args.evidence / "build"
    mounts = [
        "bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
        "--ro-bind", str(build), str(ROOT / "build"),
        "--bind", str(build / "native-locks"), str(ROOT / "build/native-locks"),
        "--bind", str(output), str(output), "--setenv", "ZETA_INSTALL_ROOT", str(output),
    ]
    if baseline:
        for name in MODULES:
            mounts.extend(["--ro-bind", str(args.baseline / name), str(ROOT / "common/zeta_forge" / name)])
    command = [*mounts, sys.executable, "-B", "-c", "from publication_benchmark import measure; measure()",
               "install", *targets, "--profile", args.profile]
    result = subprocess.run(command, cwd=HERE, text=True, stdout=subprocess.PIPE, check=False)
    if result.returncode:
        raise RuntimeError(f"Install failed ({result.returncode}): {result.stdout[-1500:]}")
    return json.loads(result.stdout.splitlines()[-1])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=("release", "debug"))
    parser.add_argument("evidence", type=Path)
    parser.add_argument("baseline", type=Path, help="saved native_publish.py and native_transaction.py")
    args = parser.parse_args()
    args.evidence = args.evidence.resolve(strict=True)
    args.baseline = args.baseline.resolve(strict=True)
    if (args.evidence / ".forge-phase4").read_text().strip() != str(ROOT):
        parser.error("Expected a Phase 4 evidence directory for this checkout")
    for name in MODULES:
        if not (args.baseline / name).is_file():
            parser.error(f"Missing baseline module {name}")
    stage = args.evidence / "build/staging" / args.profile

    def receipts() -> list[str]:
        return [json.loads((stage / target / ".zeta-build-complete.json").read_text())["build_id"]
                for target in TARGETS]

    original = receipts()
    print(json.dumps({"profile": args.profile, "build_ids": original}), flush=True)
    samples = []
    for trial in range(3):
        for baseline in (True, False):
            for scenario in ("first", "incremental"):
                with tempfile.TemporaryDirectory(dir=args.evidence, prefix="install-") as directory:
                    output = Path(directory)
                    if scenario == "incremental":
                        run(args, baseline, output, TARGETS[:2])
                    cases = ("first", "repeat") if scenario == "first" else ("incremental",)
                    for case in cases:
                        result = run(args, baseline, output, TARGETS)
                        if receipts() != original:
                            raise RuntimeError("Stage changed during benchmark")
                        if case == "repeat" and not baseline and not result["same_id"]:
                            raise RuntimeError("Identical install changed the transaction ID")
                        row = dict(result, baseline=baseline, trial=trial + 1, case=case)
                        samples.append(row)
                        print(json.dumps(row), flush=True)

    passed = True
    for case in ("first", "incremental", "repeat"):
        for key, target in (("seconds", 0.5), ("apply_dirs", 0.8)):
            old, new = (statistics.median(row[key] for row in samples
                                          if row["case"] == case and row["baseline"] == baseline)
                        for baseline in (True, False))
            print(json.dumps({"case": case, "metric": key, "original_median": old, "revised_median": new}))
            if case == "first" and new > old * (1 - target) + 1e-9:
                passed = False
    if not passed:
        raise SystemExit("First-install performance thresholds missed")


if __name__ == "__main__":
    main()
