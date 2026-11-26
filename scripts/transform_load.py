import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
import zoneinfo

LOCAL_TZ = zoneinfo.ZoneInfo("Europe/Budapest")

SEGMENT_INSERT_SQL = """
    INSERT INTO road_segments (geom_hash, road, length_m, geom)
    VALUES %s
    ON CONFLICT (geom_hash) DO NOTHING
"""
SEGMENT_TEMPLATE = "(%s, %s, %s, ST_GeomFromText(%s, 4326))"

MEASUREMENT_INSERT_SQL = """
    INSERT INTO traffic_measurements (
        segment_id, measurement_time, speed, free_flow, jam_factor, confidence
    )
    VALUES %s
    ON CONFLICT (segment_id, measurement_time) DO NOTHING
    RETURNING 1
"""


def connect():
    import psycopg2
    from dotenv import load_dotenv

    load_dotenv()

    return psycopg2.connect(
        host=os.getenv("DB_HOST"),
        database=os.getenv("DB_NAME"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        port=os.getenv("DB_PORT"),
    )


def get_measurement_time(data, raw_path):
    """A mérés ideje: a HERE válasz sourceUpdated mezője, ha van,
    különben az extract időpontja a fájlnévből (raw_YYYYmmdd_HHMMSS.json, UTC).
    Így ugyanaz a fájl akárhányszor újratölthető duplikátum nélkül."""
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


def _line_parts(links):
    """A HERE linkek pontjaiból (lng, lat) listák; a 2 pontnál rövidebbek kimaradnak."""
    parts = []
    for link in links:
        coords = [
            (p["lng"], p["lat"])
            for p in link.get("points", [])
            if p.get("lat") is not None and p.get("lng") is not None
        ]
        if len(coords) >= 2:
            parts.append(coords)
    return parts


def transform(data):
    """Visszaad két szótárat, mindkettő geom_hash szerint kulcsolva:
    segments:     hash -> (hash, road, length_m, wkt)
    measurements: hash -> (speed, free_flow, jam_factor, confidence)
    """
    segments = {}
    measurements = {}

    for item in data.get("results", []):
        location = item.get("location", {})
        road = location.get("description")
        if not road:
            continue

        flow = item.get("currentFlow", {})
        speed = flow.get("speed")
        free_flow = flow.get("freeFlow")
        if speed is None or free_flow is None:
            continue

        links = location.get("shape", {}).get("links", [])
        parts = _line_parts(links)
        if not parts:
            continue

        # A szakasz azonosítója: út neve + ~1 m-re kerekített koordináták.
        # Ugyanaz a szakasz minden futásnál ugyanazt a hash-t kapja.
        key = road + "|" + ";".join(
            ",".join(f"{lng:.5f} {lat:.5f}" for lng, lat in part) for part in parts
        )
        geom_hash = hashlib.md5(key.encode("utf-8")).hexdigest()

        length = location.get("length")
        if length is None:
            # Csak azok a linkek számítanak, amelyek a geometriába is bekerültek.
            length = sum(
                link.get("length") or 0
                for link in links
                if len(link.get("points", [])) >= 2
            ) or None

        wkt = "MULTILINESTRING(" + ",".join(
            "(" + ",".join(f"{lng} {lat}" for lng, lat in part) + ")" for part in parts
        ) + ")"

        segments[geom_hash] = (geom_hash, road, length, wkt)
        measurements[geom_hash] = (
            speed,
            free_flow,
            flow.get("jamFactor"),
            flow.get("confidence"),
        )

    return segments, measurements


def load(conn, segments, measurements, measurement_time):
    """Beírja a szakaszokat és a méréseket. A tranzakciót a hívó kezeli.
    Visszatér az újonnan beszúrt mérések számával."""
    from psycopg2.extras import execute_values

    with conn.cursor() as cur:
        execute_values(
            cur,
            SEGMENT_INSERT_SQL,
            list(segments.values()),
            template=SEGMENT_TEMPLATE,
            page_size=1000,
        )

        cur.execute(
            "SELECT geom_hash, id FROM road_segments WHERE geom_hash = ANY(%s)",
            (list(segments.keys()),),
        )
        segment_ids = dict(cur.fetchall())

        rows = [
            (segment_ids[h], measurement_time, *values)
            for h, values in measurements.items()
            if h in segment_ids
        ]

        inserted = execute_values(
            cur, MEASUREMENT_INSERT_SQL, rows, page_size=1000, fetch=True
        )

    return len(inserted)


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
    segments, measurements = transform(data)

    # 0 használható szakasz = valami elromlott (API, kulcs, válaszformátum).
    # Nem nulla kilépési kód -> a task piros lesz, és megy az értesítés.
    if not measurements:
        raise SystemExit(f"No valid segments in {raw_path}, failing the task.")

    conn = connect()
    try:
        with conn:
            inserted = load(conn, segments, measurements, measurement_time)
    finally:
        conn.close()

    print(
        f"Load completed: {len(measurements)} segments, {inserted} new measurements, "
        f"measurement_time={measurement_time.isoformat()}"
    )


if __name__ == "__main__":
    main()
