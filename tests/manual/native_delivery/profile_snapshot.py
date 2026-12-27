"""Record a profile installation, including unmanaged files and Forge ownership."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "common"))

from zeta_forge.native_artifacts import inventory
from zeta_forge.native_transaction import ownership_index


def snapshot(prefix: Path) -> dict | None:
    if not prefix.exists() and not prefix.is_symlink():
        return None
    entries = {entry["path"]: entry for entry in inventory(prefix)}
    for owner, record in ownership_index(prefix)["owners"].items():
        for path, identity in record["files"].items():
            if entries.get(path) != {"path": path, **identity}:
                raise RuntimeError(f"{owner} does not match the installed file at {prefix / path}")
    return entries


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("prefix", type=Path)
    args = parser.parse_args()
    print(json.dumps(snapshot(args.prefix), sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
