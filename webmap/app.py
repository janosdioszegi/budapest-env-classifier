import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg2
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
load_dotenv(BASE_DIR.parent / ".env")

LOCAL_TZ = ZoneInfo("Europe/Budapest")
MAX_SEGMENTS = 30000
SNAPSHOT_TOLERANCE = timedelta(minutes=30)
MIN_INTERVAL = timedelta(hours=1)
MAX_INTERVAL = timedelta(hours=4)

app = FastAPI(title="Traffic map")


def connect():
    return psycopg2.connect(
        host=os.getenv("DB_HOST"),
        database=os.getenv("DB_NAME"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        port=os.getenv("DB_PORT"),
    )


SNAPSHOT_SQL = """
    SELECT ST_AsGeoJSON(s.geom, 5), m.jam_factor, m.speed, m.free_flow, s.road,
           NULL::real AS max_jam, NULL::int AS samples
    FROM traffic_measurements m
    JOIN road_segments s ON s.id = m.segment_id
    WHERE m.measurement_time = %s
      AND s.geom && ST_MakeEnvelope(%s, %s, %s, %s, 4326)
      AND COALESCE(m.jam_factor, 0) >= %s
    LIMIT %s
"""

INTERVAL_SQL = """
    SELECT ST_AsGeoJSON(s.geom, 5),
           avg(m.jam_factor), avg(m.speed), avg(m.free_flow), s.road,
           max(m.jam_factor), count(*)
    FROM traffic_measurements m
    JOIN road_segments s ON s.id = m.segment_id
    WHERE m.measurement_time >= %s
      AND m.measurement_time < %s
      AND s.geom && ST_MakeEnvelope(%s, %s, %s, %s, 4326)
    GROUP BY s.id
    HAVING COALESCE(avg(m.jam_factor), 0) >= %s
    LIMIT %s
"""

NEAREST_TIME_SQL = """
    SELECT t
    FROM (
        SELECT DISTINCT measurement_time AS t
        FROM traffic_measurements
        WHERE measurement_time BETWEEN %s AND %s
    ) times
    ORDER BY abs(extract(epoch FROM t - %s))
    LIMIT 1
"""

INTERVAL_INFO_SQL = """
    SELECT count(DISTINCT measurement_time), min(measurement_time), max(measurement_time)
    FROM traffic_measurements
    WHERE measurement_time >= %s AND measurement_time < %s
"""


def parse_time(value, name):
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(400, f"Érvénytelen időpont ({name}): {value}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=LOCAL_TZ)
    return dt


def to_segments(rows):
    return [
        [json.loads(geojson)["coordinates"], jam, speed, free_flow, road, max_jam, samples]
        for geojson, jam, speed, free_flow, road, max_jam, samples in rows[:MAX_SEGMENTS]
    ]


def iso(dt):
    return dt.isoformat() if dt else None


@app.get("/")
def index():
    return FileResponse(BASE_DIR / "index.html")


@app.get("/api/range")
def time_range():
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT min(measurement_time), max(measurement_time) FROM traffic_measurements"
            )
            first, last = cur.fetchone()
    finally:
        conn.close()
    return {"first": iso(first), "last": iso(last)}


@app.get("/api/traffic")
def traffic(
    south: float,
    west: float,
    north: float,
    east: float,
    min_jam: float = 0,
    at: str | None = None,
    start: str | None = None,
    end: str | None = None,
):
    bbox = (west, south, east, north)

    if start or end:
        if not (start and end):
            raise HTTPException(400, "Az intervallumhoz kezdő és záró időpont is kell.")
        start_dt = parse_time(start, "kezdet")
        end_dt = parse_time(end, "vége")
        if not MIN_INTERVAL <= end_dt - start_dt <= MAX_INTERVAL:
            raise HTTPException(400, "Az intervallum 1 és 4 óra közötti lehet.")
        return interval_view(start_dt, end_dt, bbox, min_jam)

    at_dt = parse_time(at, "időpont") if at else None
    return snapshot_view(at_dt, bbox, min_jam)


def snapshot_view(at_dt, bbox, min_jam):
    conn = connect()
    try:
        with conn.cursor() as cur:
            if at_dt is None:
                cur.execute("SELECT max(measurement_time) FROM traffic_measurements")
            else:
                cur.execute(
                    NEAREST_TIME_SQL,
                    (at_dt - SNAPSHOT_TOLERANCE, at_dt + SNAPSHOT_TOLERANCE, at_dt),
                )
            row = cur.fetchone()
            measurement_time = row[0] if row else None

            if measurement_time is None:
                message = (
                    "Még nincs adat a traffic_measurements táblában."
                    if at_dt is None
                    else "Ennek az időpontnak a ±30 perces környezetében nincs mérés."
                )
                return {"mode": "snapshot", "requested": iso(at_dt), "measurement_time": None,
                        "segments": [], "truncated": False, "message": message}

            cur.execute(SNAPSHOT_SQL, (measurement_time, *bbox, min_jam, MAX_SEGMENTS + 1))
            rows = cur.fetchall()
    finally:
        conn.close()

    return {
        "mode": "snapshot",
        "requested": iso(at_dt),
        "measurement_time": iso(measurement_time),
        "segments": to_segments(rows),
        "truncated": len(rows) > MAX_SEGMENTS,
        "message": None,
    }


def interval_view(start_dt, end_dt, bbox, min_jam):
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(INTERVAL_INFO_SQL, (start_dt, end_dt))
            measurements, first, last = cur.fetchone()

            if not measurements:
                return {"mode": "interval", "start": iso(start_dt), "end": iso(end_dt),
                        "measurements": 0, "segments": [], "truncated": False,
                        "message": "Ebben az intervallumban nincs mérés."}

            cur.execute(INTERVAL_SQL, (start_dt, end_dt, *bbox, min_jam, MAX_SEGMENTS + 1))
            rows = cur.fetchall()
    finally:
        conn.close()

    return {
        "mode": "interval",
        "start": iso(start_dt),
        "end": iso(end_dt),
        "measurements": measurements,
        "first": iso(first),
        "last": iso(last),
        "segments": to_segments(rows),
        "truncated": len(rows) > MAX_SEGMENTS,
        "message": None,
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
