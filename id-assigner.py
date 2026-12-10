import argparse
import re
import sys
from pathlib import Path


def already_has_id(base_name: str, prefix: str) -> bool:
    """Return True if base_name already ends with prefix or a <prefix><digits> ID."""
    pattern = re.compile(rf"{re.escape(prefix)}\d+$")
    return base_name.endswith(prefix) or bool(pattern.search(base_name))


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
) -> tuple[str, int]:
    """Find the next ID that does not collide with existing or planned names."""
    while True:
        id_str = f"{prefix}{counter:0{width}d}"
        counter += 1
        # Check against both the <sep><id_str> marker and exact candidate filename
        marker = f"{sep}{id_str}"
        collision = (
            any(marker in entry.name for entry in parent.iterdir())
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
) -> None:
    counter = 1
    planned_by_parent: dict[Path, set[str]] = {}

    for raw in raw_paths:
        target = Path(raw)

        if not target.exists():
            print(f"[SKIP - missing] {target}", file=sys.stderr)
            continue

        resolved = target.resolve()
        parent = resolved.parent

        if not resolved.is_symlink() and resolved.is_dir():
            # Re-evaluate via target when dry_run or before rename
            pass

        base, ext = split_target_name(resolved)

        if already_has_id(base, prefix):
            print(f"[SKIP - already has prefix/ID] {resolved.name}")
            continue

        reserved = planned_by_parent.setdefault(parent, set())
        assigned_id, counter = next_available_id(
            parent=parent,
            prefix=prefix,
            sep=sep,
            suffix=ext,
            width=width,
            counter=counter,
            reserved_names=reserved,
        )

        new_name = f"{base}{sep}{assigned_id}{ext}"
        new_path = parent / new_name
        reserved.add(new_name)

        if dry_run:
            print(f"[DRY-RUN] {resolved.name} -> {new_name}")
        else:
            resolved.rename(new_path)
            print(f"[RENAMED] {resolved.name} -> {new_name}")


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
    rename_targets(
        raw_paths=args.paths,
        prefix=args.prefix,
        width=args.width,
        sep=args.sep,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    main()


