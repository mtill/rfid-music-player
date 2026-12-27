import argparse
import json
import os
import re
import sys
from pathlib import Path

DEFAULT_DB = Path("id-assigner.json")  # relative to the current working directory
DEFAULT_SETTINGS = {"prefix": "", "width": 3, "sep": "-", "start": 1, "hidden": False}


def check_settings(db: dict, db_path: Path, dry_run: bool) -> dict:
    """Return the settings. Add missing ones to the file and stop until a prefix is set."""
    current = db.get("settings", {})
    if not isinstance(current, dict):
        sys.exit(f"Error: 'settings' in {db_path} must be an object.")
    unknown = set(current) - set(DEFAULT_SETTINGS)
    if unknown:
        sys.exit(f"Error: unknown settings in {db_path}: {', '.join(sorted(unknown))}")
    settings = db["settings"] = {**DEFAULT_SETTINGS, **current}

    for key, default in DEFAULT_SETTINGS.items():
        if type(settings[key]) is not type(default):
            sys.exit(f"Error: setting '{key}' in {db_path} must be like {json.dumps(default)}.")
    if settings["width"] < 1 or settings["start"] < 0:
        sys.exit("Error: 'width' must be at least 1 and 'start' 0 or greater.")

    if not settings["prefix"]:
        if not dry_run:
            save_db(db, db_path)
        sys.exit(f"Set 'prefix' under 'settings' in {db_path}, then run again.")
    return settings


def load_db(path: Path) -> dict:
    """Load the database. A damaged file stops the run so it is never overwritten."""
    if not path.exists():
        return {"next": 1, "items": {}}
    try:
        db = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(db["next"], int) or not isinstance(db["items"], dict):
            raise ValueError("unexpected structure")
    except (OSError, ValueError, KeyError, TypeError) as err:
        sys.exit(f"Error: cannot read database {path}: {err}")
    return db


def save_db(db: dict, path: Path) -> None:
    """Write atomically: a crash leaves either the old or the new file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(db, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def split_target_name(path: Path) -> tuple[str, str]:
    """Split into (stem, suffix). Directories and names like .bashrc have no suffix."""
    if path.is_dir() or (path.name.startswith(".") and path.name.count(".") == 1):
        return path.name, ""
    stem, suffix = path.stem, path.suffix
    if stem.lower().endswith(".tar") and len(stem) > 4:  # keep .tar.gz and the like together
        stem, suffix = stem[:-4], stem[-4:] + suffix
    return stem, suffix


def find_id(base: str, prefix: str, sep: str) -> re.Match | None:
    """Match a trailing <prefix><digits> label. Group 1 is the ID, group 2 the number."""
    return re.search(rf"(?:^|{re.escape(sep)})({re.escape(prefix)}(\d+))$", base)


def strip_label(base: str, prefix: str, sep: str) -> str:
    """Remove a trailing [<sep>]<prefix>[<digits>] label."""
    return re.sub(rf"(?:{re.escape(sep)})?{re.escape(prefix)}\d*$", "", base) or base


def collect(roots: list[str], include_hidden: bool, excluded: set[Path]) -> list[Path]:
    """Return every target, parents before children. Symlinks are never touched."""
    found: dict[Path, None] = {}  # ordered, no duplicates

    def add(path: Path) -> None:
        # Skip databases left by runs from other folders too
        if not path.is_symlink() and path not in excluded and path.name != DEFAULT_DB.name:
            found[path] = None

    for raw in roots:
        if Path(raw).is_symlink() or not Path(raw).exists():
            print(f"[SKIP - missing or symlink] {raw}", file=sys.stderr)
            continue
        root = Path(raw).resolve()
        add(root)
        for current, dirs, files in os.walk(root):
            if not include_hidden:
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                files = [f for f in files if not f.startswith(".")]
            dirs.sort()
            for name in dirs + sorted(files):
                add(Path(current) / name)
    return list(found)


def register_existing(targets: list[Path], db: dict, prefix: str, sep: str) -> None:
    """Record labels already on disk, so their numbers are never issued again."""
    for path in targets:
        match = find_id(split_target_name(path)[0], prefix, sep)
        if not match:
            continue
        id_str, number = match.group(1), int(match.group(2))
        db["next"] = max(db["next"], number + 1)
        record = db["items"].get(id_str)
        if record is None:
            db["items"][id_str] = {"emoji": "", "path": str(path)}
        elif record["path"] != str(path):
            if Path(record["path"]).exists():
                print(f"[DUPLICATE {id_str}] {path} (also {record['path']})", file=sys.stderr)
            else:
                record["path"] = str(path)  # moved outside this script


def move_paths(db: dict, old: Path, new: Path) -> None:
    """Update stored paths after a rename, including everything inside a folder."""
    for record in db["items"].values():
        path = Path(record["path"])
        if path == old or old in path.parents:
            record["path"] = str(new / path.relative_to(old))


def rename_targets(args: argparse.Namespace) -> None:
    db_path = args.db.expanduser().resolve()
    db = load_db(db_path)
    settings = check_settings(db, db_path, args.dry_run)
    db["next"] = max(db["next"], settings["start"])
    prefix, sep = settings["prefix"], settings["sep"]

    excluded = {db_path, Path(__file__).resolve()}
    targets = collect(args.paths, settings["hidden"], excluded)
    register_existing(targets, db, prefix, sep)

    # Plan top-down, so folders get lower numbers than their contents
    plan = []
    for path in targets:
        base, ext = split_target_name(path)
        labelled = find_id(base, prefix, sep) is not None or base.endswith(prefix)
        if labelled and not args.replace:
            continue

        emoji = ""
        if labelled:
            old_id = find_id(base, prefix, sep)
            record = db["items"].get(old_id.group(1)) if old_id else None
            if record and record["path"] == str(path):
                emoji = record["emoji"]  # keep the manually added emoji
            base = strip_label(base, prefix, sep)

        id_str = f"{prefix}{db['next']:0{settings['width']}d}"
        db["next"] += 1
        db["items"][id_str] = {"emoji": emoji, "path": str(path)}
        plan.append((path, f"{base}{sep}{id_str}{ext}", id_str))

    if not args.dry_run:
        save_db(db, db_path)

    # Rename deepest first, so parent paths stay valid
    failed = 0
    for path, new_name, id_str in sorted(plan, key=lambda p: len(p[0].parts), reverse=True):
        if args.dry_run:
            print(f"[DRY-RUN] {path} -> {new_name}")
            continue
        new_path = path.with_name(new_name)
        try:
            if new_path.exists():
                raise FileExistsError(f"{new_name} already exists")
            path.rename(new_path)
        except OSError as err:
            print(f"[FAILED] {path}: {err}", file=sys.stderr)
            del db["items"][id_str]  # the number stays used
            failed += 1
        else:
            # Retire the replaced record
            for key, record in list(db["items"].items()):
                if key != id_str and record["path"] == str(path):
                    del db["items"][key]
            move_paths(db, path, new_path)
            if path in db_path.parents:  # the folder holding the database moved
                db_path = new_path / db_path.relative_to(path)
            print(f"[RENAMED] {path} -> {new_name}")
        save_db(db, db_path)

    if failed:
        sys.exit(1)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Recursively append globally unique IDs to files and folders. "
        "Prefix, width, separator, start and hidden are set in the JSON database."
    )
    parser.add_argument("paths", nargs="+", help="Files or folders to process recursively.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help=f"JSON database (default: ./{DEFAULT_DB}).")
    parser.add_argument("-r", "--replace", action="store_true", help="Give labelled items a new ID.")
    parser.add_argument("--dry-run", action="store_true", help="Preview without changing anything.")
    return parser.parse_args()


def main() -> None:
    rename_targets(parse_args())


if __name__ == "__main__":
    main()


