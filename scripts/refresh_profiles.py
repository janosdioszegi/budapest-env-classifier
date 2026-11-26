import sys
import time

from db import connect

VIEWS = [
    "segment_hex_overlap",
    "segment_traffic_profile",
    "hex_traffic_profile",
    "air_grid_profile",
    "air_station_profile",
    "air_grid_index",
    "air_station_index",
]


def main():
    conn = connect()
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            for view in VIEWS:
                started = time.monotonic()
                cur.execute(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {view}")
                print(f"Refreshed {view} in {time.monotonic() - started:.1f} s")
    finally:
        conn.close()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("Usage: refresh_profiles.py <PROJECT_ROOT>")
    main()
