import glob
import json
import os
import sys

from transform_load import connect, get_measurement_time, load, transform


def main():
    if len(sys.argv) < 2:
        raise SystemExit("Usage: backfill_raw.py <PROJECT_ROOT>")

    data_dir = os.path.join(sys.argv[1], "data")
    files = sorted(glob.glob(os.path.join(data_dir, "raw_*.json")))

    if not files:
        print(f"No raw files in {data_dir}")
        return

    total_new = 0
    skipped = 0

    conn = connect()
    try:
        for i, path in enumerate(files, 1):
            name = os.path.basename(path)

            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                measurement_time = get_measurement_time(data, path)
            except (OSError, ValueError) as e:  # a JSONDecodeError is ValueError
                print(f"[{i}/{len(files)}] {name}: SKIPPED ({e})")
                skipped += 1
                continue

            segments, measurements = transform(data)
            if not measurements:
                print(f"[{i}/{len(files)}] {name}: SKIPPED (no valid segments)")
                skipped += 1
                continue

            with conn:
                new = load(conn, segments, measurements, measurement_time)

            total_new += new
            print(f"[{i}/{len(files)}] {name}: {len(measurements)} segments, {new} new")
    finally:
        conn.close()

    print(f"Done: {len(files)} files, {skipped} skipped, {total_new} new measurements.")


if __name__ == "__main__":
    main()
