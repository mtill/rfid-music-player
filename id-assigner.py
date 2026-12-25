import argparse
import re
import sys
from pathlib import Path


def already_has_id(base_name: str, prefix: str) -> bool:
    """Return True if base_name already ends with prefix or a <prefix><digits> ID."""
    pattern = re.compile(rf"{re.escape(prefix)}\d+$")
    return base_name.endswith(prefix) or bool(pattern.search(base_name))


def strip_existing_id(base_name: str, prefix: str, sep: str) -> str:
    """Remove a trailing [<sep>]<prefix>[<digits>] label from base_name."""
    pattern = re.compile(rf"(?:{re.escape(sep)})?{re.escape(prefix)}\d*$")
    stripped = pattern.sub("", base_name)
    # Never reduce a name to nothing (e.g., a file that is only "ID-001")
    return stripped or base_name


def split_target_name(path: Path) -> tuple[str, str]:
    """Split a file into (stem, suffix), or treat directories/dot-prefixed files as (name, '')."""
    # Treat directories and leading-dot names without another dot (e.g., ".bashrc") as having no extension
    if path.is_dir() or (path.name.startswith(".") and path.name.count(".") == 1):
        return path.name, ""
    return path.stem, path.suffix


def next_available_id(
    parent: Path,
    prefix: str,
    sep: str,
    suffix: str,
    width: int,
    counter: int,
    reserved_names: set[str],
    ignore_name: str | None = None,
) -> tuple[str, int]:
    """Find the next ID that does not collide with existing or planned names.

    ignore_name: an existing entry name to leave out of the collision check
    (the item currently being relabelled, so it doesn't collide with itself).
    """
    while True:
        id_str = f"{prefix}{counter:0{width}d}"
        counter += 1
        # Check against both the <sep><id_str> marker and exact candidate filename
        marker = f"{sep}{id_str}"
        collision = (
            any(
                marker in entry.name
                for entry in parent.iterdir()
                if entry.name != ignore_name
            )
            or any(marker in planned for planned in reserved_names)
        )
        if not collision:
            return id_str, counter


def rename_targets(
    raw_paths: list[str],
    prefix: str,
    width: int = 3,
    sep: str = "-",
    dry_run: bool = False,
    replace: bool = False,
    start: int = 1,
) -> None:
    counter = start
    planned_by_parent: dict[Path, set[str]] = {}

    for raw in raw_paths:
        target = Path(raw)

        if not target.exists():
            print(f"[SKIP - missing] {target}", file=sys.stderr)
            continue

        resolved = target.resolve()
        parent = resolved.parent

        base, ext = split_target_name(resolved)

        has_id = already_has_id(base, prefix)
        if has_id:
            if not replace:
                #print(f"[SKIP - already has prefix/ID] {resolved.name}")
                continue
            base = strip_existing_id(base, prefix, sep)

        reserved = planned_by_parent.setdefault(parent, set())
        assigned_id, counter = next_available_id(
            parent=parent,
            prefix=prefix,
            sep=sep,
            suffix=ext,
            width=width,
            counter=counter,
            reserved_names=reserved,
            ignore_name=resolved.name if has_id else None,
        )

        new_name = f"{base}{sep}{assigned_id}{ext}"
        new_path = parent / new_name

        if new_name == resolved.name:
            #print(f"[SKIP - unchanged] {resolved.name}")
            continue

        reserved.add(new_name)

        tag = "REPLACED" if has_id else "RENAMED"
        if dry_run:
            print(f"[DRY-RUN] {resolved.name} -> {new_name}")
        else:
            resolved.rename(new_path)
            print(f"[{tag}] {resolved.name} -> {new_name}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Append prefixed IDs to files (before extension) and folders."
    )
    parser.add_argument(
        "-p",
        "--prefix",
        required=True,
        help="Prefix for generated IDs (e.g., 'PROJ-' or 'ID-').",
    )
    parser.add_argument(
        "paths",
        nargs="+",
        help="One or more file or folder paths to process.",
    )
    parser.add_argument(
        "--width",
        type=int,
        default=3,
        help="Zero-padding width for the numeric ID (default: 3 -> 001).",
    )
    parser.add_argument(
        "--sep",
        default="-",
        help="Separator before the appended ID (default: '-').",
    )
    parser.add_argument(
        "-r",
        "--replace",
        action="store_true",
        help="Replace an existing label (prefix + digits) instead of skipping the item.",
    )
    parser.add_argument(
        "-s",
        "--start",
        type=int,
        default=1,
        help="Number to start labelling from (default: 1).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview renames without modifying files or folders.",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.width < 1:
        print("Error: --width must be at least 1.", file=sys.stderr)
        sys.exit(2)
    if args.start < 0:
        print("Error: --start must be 0 or greater.", file=sys.stderr)
        sys.exit(2)
    rename_targets(
        raw_paths=args.paths,
        prefix=args.prefix,
        width=args.width,
        sep=args.sep,
        dry_run=args.dry_run,
        replace=args.replace,
        start=args.start,
    )


if __name__ == "__main__":
    main()

