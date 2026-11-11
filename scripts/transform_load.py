import json
import os
import re
import sys
from datetime import datetime, timezone
import zoneinfo

import psycopg2
from psycopg2.extras import execute_values
from dotenv import load_dotenv

LOCAL_TZ = zoneinfo.ZoneInfo("Europe/Budapest")

COLUMNS = [
    "road",
    "speed",
    "free_flow",
    "jam_factor",
    "congestion_index",
    "confidence",
    "start_lat",
    "start_lng",
    "end_lat",
    "end_lng",
    "segment_length",
    "measurement_time",
]

INSERT_SQL = f"""
    INSERT INTO traffic_flow ({", ".join(COLUMNS)})
    VALUES %s
    ON CONFLICT (
        road,
        start_lat,
        start_lng,
        end_lat,
        end_lng,
        measurement_time
    ) DO NOTHING
"""


def get_measurement_time(data, raw_path):
    source_updated = data.get("sourceUpdated")

    if source_updated:
        dt = datetime.fromisoformat(source_updated.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    else:
        match = re.search(r"raw_(\d{8}_\d{6})\.json$", os.path.basename(raw_path))
        if not match:
            raise ValueError(f"Cannot determine measurement time for {raw_path}")
        dt = datetime.strptime(match.group(1), "%Y%m%d_%H%M%S").replace(
            tzinfo=timezone.utc
        )

    return dt.astimezone(LOCAL_TZ)


def transform(data, measurement_time):
    rows = []

    for item in data.get("results", []):

        location_obj = item.get("location", {})
        description = location_obj.get("description")

        if not description:
            continue

        flow = item.get("currentFlow", {})

        speed = flow.get("speed")
        free_flow = flow.get("freeFlow")
        jam_factor = flow.get("jamFactor")
        confidence = flow.get("confidence")

        if speed is None or free_flow is None:
            continue

        links = location_obj.get("shape", {}).get("links", [])

        for link in links:

            points = link.get("points", [])
            if len(points) < 2:
                continue

            start = points[0]
            end = points[-1]

            rows.append((
                description,
                speed,
                free_flow,
                jam_factor,
                jam_factor,
                confidence,
                start.get("lat"),
                start.get("lng"),
                end.get("lat"),
                end.get("lng"),
                link.get("length"),
                measurement_time,
            ))

    return rows


def load(rows):
    load_dotenv()

    conn = psycopg2.connect(
        host=os.getenv("DB_HOST"),
        database=os.getenv("DB_NAME"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        port=os.getenv("DB_PORT"),
    )

    try:
        with conn, conn.cursor() as cur:
            execute_values(cur, INSERT_SQL, rows, page_size=1000)
            inserted = cur.rowcount
    finally:
        conn.close()

    return inserted


def main():
    if len(sys.argv) < 3 or not sys.argv[2] or sys.argv[2] == "None":
        raise SystemExit(
            "Usage: transform_load.py <PROJECT_ROOT> <raw_json_path> "
            "(no raw file path received from extract)"
        )

    raw_path = sys.argv[2]
    print("Processing:", raw_path)

    with open(raw_path, "r", encoding="utf-8") as f:
        data = json.load(f)

    measurement_time = get_measurement_time(data, raw_path)
    rows = transform(data, measurement_time)

    if not rows:
        print("No valid rows, nothing to load.")
        return

    load(rows)
    print(f"Load completed: {len(rows)} rows, measurement_time={measurement_time.isoformat()}")


if __name__ == "__main__":
    main()
