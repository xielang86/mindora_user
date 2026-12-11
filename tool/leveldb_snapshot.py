"""Copy or compare stopped User Server LevelDB databases.

Run with the server's Python environment. Stop any process using the database
before opening it. A snapshot creates a new private directory with the verified
LevelDB at OUTPUT/db. Transfer the completed snapshot over SSH to a new path.
Compare reports only aggregate counts and exits 1 if the databases differ.
"""

import argparse
import json
import shutil
from pathlib import Path

import plyvel


BATCH_BYTES = 4 * 1024 * 1024


def open_db(path):
    if not (path / "CURRENT").is_file():
        raise ValueError(f"No LevelDB found at {path}")
    return plyvel.DB(str(path), create_if_missing=False, paranoid_checks=True)


def compare(source, target):
    counts = dict(identical=0, different=0, source_only=0, target_only=0)
    with source.iterator(verify_checksums=True, fill_cache=False) as left, \
         target.iterator(verify_checksums=True, fill_cache=False) as right:
        a, b = next(left, None), next(right, None)
        while a is not None or b is not None:
            if b is None or (a is not None and a[0] < b[0]):
                counts["source_only"] += 1
                a = next(left, None)
            elif a is None or b[0] < a[0]:
                counts["target_only"] += 1
                b = next(right, None)
            else:
                counts["identical" if a[1] == b[1] else "different"] += 1
                a, b = next(left, None), next(right, None)
    return counts


def databases_differ(counts):
    return any(counts[field] for field in ("different", "source_only", "target_only"))


def copy_entries(source, target):
    batch = target.write_batch(sync=True)
    size = 0
    with source.iterator(verify_checksums=True, fill_cache=False) as entries:
        for key, value in entries:
            batch.put(key, value)
            size += len(key) + len(value) + 16
            if size >= BATCH_BYTES:
                batch.write()
                batch.clear()
                size = 0
    if size:
        batch.write()


def snapshot(source_path, output):
    if output.is_relative_to(source_path):
        raise ValueError("Snapshot output must be outside the source database")
    with open_db(source_path) as source:
        output.mkdir(mode=0o700, exist_ok=False)
        staging = output / "db.partial"
        try:
            with plyvel.DB(str(staging), create_if_missing=True, error_if_exists=True) as target:
                copy_entries(source, target)
            with open_db(staging) as target:
                counts = compare(source, target)
            if databases_differ(counts):
                raise ValueError("Snapshot verification failed")
            destination = output / "db"
            staging.rename(destination)
        except BaseException:
            shutil.rmtree(output)
            raise
    return {"database": str(destination), "keys": counts["identical"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, argument in (("snapshot", "output"), ("compare", "target")):
        command = commands.add_parser(name)
        command.add_argument("--source", type=Path, required=True)
        command.add_argument(f"--{argument}", type=Path, required=True)
    args = parser.parse_args()

    try:
        source = args.source.resolve()
        if args.command == "snapshot":
            print(json.dumps(snapshot(source, args.output.resolve())))
            return 0
        target = args.target.resolve()
        if source == target:
            raise ValueError("Choose two distinct database paths")
        with open_db(source) as left, open_db(target) as right:
            counts = compare(left, right)
        print(json.dumps(counts))
        return int(databases_differ(counts))
    except (OSError, ValueError, plyvel.Error) as exc:
        parser.exit(2, f"LevelDB operation failed: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
