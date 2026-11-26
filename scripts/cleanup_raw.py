import argparse
import os
import re
from datetime import datetime, timedelta, timezone

RAW_FILE = re.compile(r"^raw_(\d{8}_\d{6})\.json(\.tmp)?$")


def main():
    parser = argparse.ArgumentParser(description="Delete old raw HERE JSON files.")
    parser.add_argument("project_root")
    parser.add_argument("--keep-days", type=float, default=2.0)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    data_dir = os.path.join(args.project_root, "data")
    if not os.path.isdir(data_dir):
        print(f"No data directory at {data_dir}, nothing to do.")
        return

    cutoff = datetime.now(timezone.utc) - timedelta(days=args.keep_days)

    deleted = kept = 0
    freed_bytes = 0

    for entry in os.scandir(data_dir):
        if not entry.is_file(follow_symlinks=False):
            continue

        match = RAW_FILE.match(entry.name)
        if not match:
            continue

        file_time = datetime.strptime(match.group(1), "%Y%m%d_%H%M%S").replace(
            tzinfo=timezone.utc
        )
        if file_time >= cutoff:
            kept += 1
            continue

        size = entry.stat(follow_symlinks=False).st_size
        if args.dry_run:
            print("Would delete:", entry.name)
        else:
            os.remove(entry.path)
        deleted += 1
        freed_bytes += size

    verb = "Would delete" if args.dry_run else "Deleted"
    print(
        f"{verb} {deleted} files ({freed_bytes / 1024 / 1024:.1f} MB), "
        f"kept {kept} files newer than {cutoff.astimezone().strftime('%Y-%m-%d %H:%M')}."
    )


if __name__ == "__main__":
    main()
