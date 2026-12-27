#!/usr/bin/env python3
# coding=utf-8


"""Append unique IDs to the names of files and folders.

Settings and the ID counter are kept in a JSON file, the ID assignments in a
CSV file of the same name next to it. 'emoji' and 'title' may be edited by hand.
"""

import argparse
import csv
import io
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path

DEFAULT_CONFIG = Path("id-assigner.json")  # relative to the current working directory
DEFAULT_SETTINGS = {"prefix": "", "width": 3, "sep": "-", "hidden": False, "recursive": True}


def now() -> str:
    """Local time with UTC offset, e.g. 2026-12-27T14:30:00+01:00."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


@dataclass
class Record:
    id: str
    emoji: str
    title: str
    path: str
    added: str = field(default_factory=now)  # when the script created the row


CSV_FIELDS = [column.name for column in fields(Record)]


@dataclass
class Database:
    path: Path  # the JSON file
    settings: dict
    next: int
    records: dict[str, Record]

    @property
    def csv_path(self) -> Path:
        return self.path.with_suffix(".csv")

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)

        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(asdict(record) for record in self.records.values())
        # The byte order mark lets Excel display emoji and umlauts correctly
        write_atomically(self.csv_path, buffer.getvalue(), "utf-8-sig")

        config = {"settings": self.settings, "next": self.next}
        write_atomically(self.path, json.dumps(config, indent=2, ensure_ascii=False), "utf-8")


def write_atomically(path: Path, text: str, encoding: str) -> None:
    """A crash leaves either the old or the new file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding=encoding, newline="")
    os.replace(tmp, path)


def load_config(path: Path) -> tuple[dict, int]:
    """Return (settings, next number). Missing settings get their defaults."""
    config = {}
    if path.exists():
        try:
            config = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            sys.exit(f"Error: cannot read {path}: {err}")
    if not isinstance(config, dict) or set(config) - {"settings", "next"}:
        sys.exit(f"Error: {path} may only contain 'settings' and 'next'.")

    current, number = config.get("settings", {}), config.get("next", 1)
    if not isinstance(current, dict) or type(number) is not int:
        sys.exit(f"Error: 'settings' must be an object and 'next' an integer in {path}.")
    if unknown := set(current) - set(DEFAULT_SETTINGS):
        sys.exit(f"Error: unknown settings in {path}: {', '.join(sorted(unknown))}")

    settings = {**DEFAULT_SETTINGS, **current}
    for key, default in DEFAULT_SETTINGS.items():
        if type(settings[key]) is not type(default):
            sys.exit(f"Error: setting '{key}' in {path} must be like {json.dumps(default)}.")
    if settings["width"] < 1 or number < 0:
        sys.exit("Error: 'width' must be at least 1 and 'next' 0 or greater.")
    return settings, number


def load_records(path: Path) -> dict[str, Record]:
    """A damaged file stops the run so it is never overwritten."""
    if not path.exists():
        return {}
    records = {}
    try:
        with path.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file, strict=True)
            if sorted(reader.fieldnames or []) != sorted(CSV_FIELDS):
                raise ValueError(f"the header must be {','.join(CSV_FIELDS)}")
            for row in reader:
                if None in row or None in row.values() or not row["id"] or not row["path"]:
                    raise ValueError(f"invalid row at line {reader.line_num}")
                if row["id"] in records:
                    raise ValueError(f"ID {row['id']} appears twice")
                records[row["id"]] = Record(**row)
    except (OSError, ValueError, csv.Error) as err:
        sys.exit(f"Error: cannot read {path}: {err}")
    return records


def load_database(path: Path, dry_run: bool) -> Database:
    if path.suffix.lower() == ".csv":
        sys.exit("Error: --config must name the JSON file, not the CSV file.")
    settings, number = load_config(path)
    db = Database(path, settings, number, {})
    db.records = load_records(db.csv_path)

    # Never reissue a listed number, even if the counter was lost
    for id_str in db.records:
        if match := re.search(r"\d+$", id_str):
            db.next = max(db.next, int(match.group()) + 1)

    if not settings["prefix"]:
        if not dry_run:
            db.save()
        sys.exit(f"Set 'prefix' under 'settings' in {path}, then run again.")
    return db


def split_name(path: Path) -> tuple[str, str]:
    """Split into (stem, suffix). Directories and names like .bashrc have no suffix."""
    if path.is_dir():
        return path.name, ""
    stem, suffix = path.stem, path.suffix
    if stem.lower().endswith(".tar") and len(stem) > 4:  # keep .tar.gz and the like together
        stem, suffix = stem[:-4], stem[-4:] + suffix
    return stem, suffix


def find_id(stem: str, settings: dict) -> re.Match | None:
    """Match a trailing ID. Group 1 is the ID, group 2 the number."""
    prefix, sep = re.escape(settings["prefix"]), re.escape(settings["sep"])
    return re.search(rf"(?:^|{sep})({prefix}(\d+))$", stem)


def strip_label(stem: str, settings: dict) -> str:
    """Remove a trailing ID or bare prefix. A name that is only a label stays."""
    prefix, sep = re.escape(settings["prefix"]), re.escape(settings["sep"])
    return re.sub(rf"(?:{sep})?{prefix}\d*$", "", stem) or stem


def collect(roots: list[str], db: Database) -> list[Path]:
    """Return every target, parents before children. Symlinks are never touched."""
    excluded = {db.path, db.csv_path, Path(__file__).resolve()}
    # Also skip config and CSV files left by runs from other folders
    excluded_names = {DEFAULT_CONFIG.name, DEFAULT_CONFIG.with_suffix(".csv").name}
    found: dict[Path, None] = {}  # ordered, no duplicates

    def add(path: Path) -> None:
        if not path.is_symlink() and path not in excluded and path.name not in excluded_names:
            found[path] = None

    for raw in roots:
        if Path(raw).is_symlink() or not Path(raw).exists():
            print(f"[SKIP - missing or symlink] {raw}", file=sys.stderr)
            continue
        root = Path(raw).resolve()
        add(root)
        for current, dirs, files in os.walk(root):
            if not db.settings["hidden"]:
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                files = [f for f in files if not f.startswith(".")]
            dirs.sort()
            for name in dirs + sorted(files):
                add(Path(current) / name)
            if not db.settings["recursive"]:
                break  # only the direct contents of the given folder
    return list(found)


def register_existing(targets: list[Path], db: Database) -> None:
    """Record IDs already on disk, so their numbers are never issued again."""
    for path in targets:
        stem = split_name(path)[0]
        if not (match := find_id(stem, db.settings)):
            continue
        id_str, number = match.group(1), int(match.group(2))
        db.next = max(db.next, number + 1)
        record = db.records.get(id_str)
        if record is None:
            title = strip_label(stem, db.settings)
            db.records[id_str] = Record(id_str, "", "" if title == id_str else title, str(path))
        elif record.path != str(path):
            if Path(record.path).exists():
                print(f"[DUPLICATE {id_str}] {path} (also {record.path})", file=sys.stderr)
            else:
                record.path = str(path)  # moved outside this script


def is_deleted(path: str) -> bool:
    """True only if the path is certainly gone, not merely inaccessible."""
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def remove_deleted(db: Database, dry_run: bool) -> None:
    """Drop the rows of deleted items. 'next' keeps their numbers from being reused."""
    tag = "DRY-RUN REMOVE" if dry_run else "REMOVED"
    for id_str, record in list(db.records.items()):
        if is_deleted(record.path):
            # Print everything, so a row can be restored by hand
            print(f"[{tag}] {id_str} {record.emoji} {record.title} ({record.path})")
            del db.records[id_str]


def plan_renames(targets: list[Path], db: Database, replace: bool) -> list[tuple[Path, str, str]]:
    """Assign IDs top-down and return (path, new name, ID) for each rename."""
    plan = []
    for path in targets:
        stem, suffix = split_name(path)
        match = find_id(stem, db.settings)
        labelled = match is not None or stem.endswith(db.settings["prefix"])
        if labelled and not replace:
            continue

        old = db.records.get(match.group(1)) if match else None
        if old and old.path != str(path):
            old = None  # a copy does not inherit emoji and title
        if labelled:
            stem = strip_label(stem, db.settings)

        id_str = f"{db.settings['prefix']}{db.next:0{db.settings['width']}d}"
        db.next += 1
        db.records[id_str] = Record(
            id_str, old.emoji if old else "", old.title if old else stem, str(path)
        )
        plan.append((path, f"{stem}{db.settings['sep']}{id_str}{suffix}", id_str))
    return plan


def move_paths(db: Database, old: Path, new: Path) -> None:
    """Update stored paths after a rename, including everything inside a folder."""
    for record in db.records.values():
        path = Path(record.path)
        if path == old or old in path.parents:
            record.path = str(new / path.relative_to(old))


def apply_renames(plan: list[tuple[Path, str, str]], db: Database) -> int:
    """Rename and return the number of failures."""
    failed = 0
    # Deepest first, so parent paths stay valid
    for path, new_name, id_str in sorted(plan, key=lambda p: len(p[0].parts), reverse=True):
        new_path = path.with_name(new_name)
        try:
            if new_path.exists():
                raise FileExistsError(f"{new_name} already exists")
            path.rename(new_path)
        except OSError as err:
            print(f"[FAILED] {path}: {err}", file=sys.stderr)
            del db.records[id_str]  # the number stays used
            failed += 1
        else:
            # Retire the replaced record
            for key, record in list(db.records.items()):
                if key != id_str and record.path == str(path):
                    del db.records[key]
            move_paths(db, path, new_path)
            if path in db.path.parents:  # the folder holding the database moved
                db.path = new_path / db.path.relative_to(path)
            print(f"[RENAMED] {path} -> {new_name}")
        db.save()
    return failed


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Append unique IDs to files and folders. "
        "Settings are in the JSON file, assignments in the CSV file of the same name."
    )
    parser.add_argument("paths", nargs="+", help="Files or folders to process.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help=f"JSON config file (default: ./{DEFAULT_CONFIG}).")
    parser.add_argument("-r", "--replace", action="store_true", help="Give labelled items a new ID.")
    parser.add_argument("--dry-run", action="store_true", help="Preview without changing anything.")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    db = load_database(args.config.expanduser().resolve(), args.dry_run)
    targets = collect(args.paths, db)
    register_existing(targets, db)  # first, so items found elsewhere keep their row
    remove_deleted(db, args.dry_run)
    plan = plan_renames(targets, db, args.replace)

    if args.dry_run:
        for path, new_name, _ in reversed(plan):
            print(f"[DRY-RUN] {path} -> {new_name}")
        return
    db.save()  # record the assignments before touching any names
    if apply_renames(plan, db):
        sys.exit(1)


if __name__ == "__main__":
    main()


