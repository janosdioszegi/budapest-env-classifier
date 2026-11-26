import argparse
import time
from datetime import date, datetime, timedelta, timezone

import requests

from db import connect

URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
SOURCE = "open-meteo-cams-europe"
BBOX = (18.682251, 47.008353, 19.566650, 47.825142)

VARIABLES = [
    "pm10",
    "pm2_5",
    "carbon_monoxide",
    "nitrogen_dioxide",
    "sulphur_dioxide",
    "ozone",
    "european_aqi",
]

EARLIEST = date(2023, 10, 1)
BATCH_SIZE = 45
CHUNK_DAYS = 14

UPSERT_SQL = f"""
    INSERT INTO air_quality_hourly (point_id, measurement_time, {", ".join(VARIABLES)})
    VALUES %s
    ON CONFLICT (point_id, measurement_time) DO UPDATE SET
        {", ".join(f"{v} = EXCLUDED.{v}" for v in VARIABLES)}
"""


def grid_points():
    west, south, east, north = BBOX
    lats = [i / 10 for i in range(round(south * 10), round(north * 10) + 1)]
    lngs = [i / 10 for i in range(round(west * 10), round(east * 10) + 1)]
    return [(lat, lng) for lat in lats for lng in lngs]


def fetch(points, start, end):
    params = {
        "latitude": ",".join(f"{lat:.2f}" for lat, _ in points),
        "longitude": ",".join(f"{lng:.2f}" for _, lng in points),
        "hourly": ",".join(VARIABLES),
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "domains": "cams_europe",
        "cell_selection": "nearest",
        "timeformat": "unixtime",
        "timezone": "GMT",
    }

    for attempt in range(1, 6):
        response = requests.get(URL, params=params, timeout=(5, 120))

        if response.status_code == 400:
            reason = response.json().get("reason", response.text)
            raise RuntimeError(f"Open-Meteo rejected the request: {reason}")

        if response.status_code == 429 or response.status_code >= 500:
            wait = 120 * attempt
            print(f"  HTTP {response.status_code}, waiting {wait} s (attempt {attempt}/5)")
            time.sleep(wait)
            continue

        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, list) else [data]

    raise RuntimeError("Open-Meteo: too many failed attempts")


def parse(results, now):
    rows = {}
    for result in results:
        lat = round(result["latitude"], 4)
        lng = round(result["longitude"], 4)
        hourly = result.get("hourly", {})
        times = hourly.get("time", [])
        columns = [hourly.get(v) or [None] * len(times) for v in VARIABLES]

        for i, t in enumerate(times):
            ts = datetime.fromtimestamp(t, tz=timezone.utc)
            if ts > now:
                continue
            values = [column[i] for column in columns]
            if all(v is None for v in values):
                continue
            rows[(lat, lng, ts)] = values
    return rows


def load(conn, rows):
    from psycopg2.extras import execute_values

    cells = sorted({(lat, lng) for lat, lng, _ in rows})

    with conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO air_grid_points (source, lat, lng, geom) VALUES %s
            ON CONFLICT (source, lat, lng) DO NOTHING
            """,
            [(SOURCE, lat, lng, lng, lat) for lat, lng in cells],
            template="(%s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))",
        )

        cur.execute("SELECT lat, lng, id FROM air_grid_points WHERE source = %s", (SOURCE,))
        point_ids = {(lat, lng): pid for lat, lng, pid in cur.fetchall()}

        data = [
            (point_ids[(lat, lng)], ts, *values)
            for (lat, lng, ts), values in rows.items()
        ]
        execute_values(cur, UPSERT_SQL, data, page_size=2000)

    return len(cells)


def main():
    parser = argparse.ArgumentParser(description="Load Open-Meteo air quality data.")
    parser.add_argument("project_root")
    parser.add_argument("--start", type=date.fromisoformat, help="YYYY-MM-DD (visszatöltés)")
    parser.add_argument("--end", type=date.fromisoformat, help="YYYY-MM-DD, alapból tegnap")
    parser.add_argument("--pause", type=float, default=60,
                        help="várakozás kérések között visszatöltésnél, másodperc")
    args = parser.parse_args()

    now = datetime.now(timezone.utc)
    today = now.date()

    if args.start:
        backfill = True
        start = args.start
        end = args.end or today - timedelta(days=1)
    else:
        backfill = False
        start = today - timedelta(days=2)
        end = today

    if start < EARLIEST:
        print(f"Archive starts at {EARLIEST}, using that instead of {start}.")
        start = EARLIEST
    if start > end:
        raise SystemExit("Start date is after end date.")

    points = grid_points()
    batches = [points[i:i + BATCH_SIZE] for i in range(0, len(points), BATCH_SIZE)]
    chunk_days = CHUNK_DAYS if backfill else (end - start).days + 1

    total_rows = 0
    conn = connect()
    try:
        chunk_start = start
        while chunk_start <= end:
            chunk_end = min(chunk_start + timedelta(days=chunk_days - 1), end)

            rows = {}
            for n, batch in enumerate(batches):
                if backfill and (total_rows or n or chunk_start != start):
                    time.sleep(args.pause)
                rows.update(parse(fetch(batch, chunk_start, chunk_end), now))

            if rows:
                with conn:
                    cells = load(conn, rows)
            else:
                cells = 0

            total_rows += len(rows)
            print(f"{chunk_start} .. {chunk_end}: {len(rows)} hourly rows for {cells} grid cells")
            chunk_start = chunk_end + timedelta(days=1)
    finally:
        conn.close()

    if total_rows == 0:
        raise SystemExit("No air quality data received.")

    print(f"Done: {total_rows} hourly rows.")


if __name__ == "__main__":
    main()
