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

    at_dt, start_dt, end_dt = parse_time_query(at, start, end)
    if start_dt:
        return interval_view(start_dt, end_dt, bbox, min_jam)
    return snapshot_view(at_dt, bbox, min_jam)


def parse_time_query(at, start, end):
    if start or end:
        if not (start and end):
            raise HTTPException(400, "Az intervallumhoz kezdő és záró időpont is kell.")
        start_dt = parse_time(start, "kezdet")
        end_dt = parse_time(end, "vége")
        if not MIN_INTERVAL <= end_dt - start_dt <= MAX_INTERVAL:
            raise HTTPException(400, "Az intervallum 1 és 4 óra közötti lehet.")
        return None, start_dt, end_dt
    return (parse_time(at, "időpont") if at else None), None, None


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

AIR_POLLUTANTS = {
    "PM10": ("pm10", "PM10"),
    "PM2.5": ("pm2_5", "PM2.5"),
    "NO2": ("nitrogen_dioxide", "NO2"),
    "O3": ("ozone", "O3"),
    "CO": ("carbon_monoxide", "CO"),
    "SO2": ("sulphur_dioxide", "SO2"),
    "EAQI": ("european_aqi", None),
    "NO": (None, "NO"),
    "NOX": (None, "NOX"),
}

AIR_SNAPSHOT_TOLERANCE = timedelta(minutes=60)

AIR_NEAREST_TIME_SQL = """
    SELECT t
    FROM (
        SELECT DISTINCT measurement_time AS t
        FROM air_quality_hourly
        WHERE measurement_time BETWEEN %s AND %s
    ) times
    ORDER BY abs(extract(epoch FROM t - %s))
    LIMIT 1
"""

STATIONS_SQL = """
    SELECT s.name, s.station_type, s.lat, s.lng, d.value
    FROM air_stations s
    LEFT JOIN air_station_daily d
           ON d.station_id = s.id AND d.pollutant = %s AND d.day = %s
    WHERE s.geom IS NOT NULL
    ORDER BY s.name
"""

STATION_ALL_POLLUTANTS_SQL = """
    SELECT s.name, d.pollutant, d.value
    FROM air_station_daily d
    JOIN air_stations s ON s.id = d.station_id
    WHERE d.day = %s AND s.geom IS NOT NULL
"""

AIR_PERIODS = {"all", "last_365_days", "winter_half", "summer_half"}


@app.get("/api/air")
def air(
    pollutant: str = "PM10",
    period: str = "all",
    at: str | None = None,
    start: str | None = None,
    end: str | None = None,
):
    if pollutant != "INDEX" and pollutant not in AIR_POLLUTANTS:
        raise HTTPException(400, f"Ismeretlen mutató: {pollutant}")
    if period != "time" and period not in AIR_PERIODS:
        raise HTTPException(400, f"Ismeretlen időszak: {period}")

    if pollutant == "INDEX":
        if period == "time":
            raise HTTPException(400, "Az összesített index csak átlagidőszakra érhető el.")
        conn = connect()
        try:
            with conn.cursor() as cur:
                return {
                    "pollutant": pollutant,
                    "period": period,
                    "grid": air_grid_index(cur, period),
                    "stations": air_stations_index(cur, period),
                }
        finally:
            conn.close()

    column, station_pollutant = AIR_POLLUTANTS[pollutant]

    result = {
        "pollutant": pollutant,
        "period": period,
        "grid": None,
        "stations": None,
    }

    conn = connect()
    try:
        with conn.cursor() as cur:
            if period == "time":
                at_dt, start_dt, end_dt = parse_time_query(at, start, end)
                if column:
                    result["grid"] = air_grid(cur, column, at_dt, start_dt, end_dt)
                if station_pollutant:
                    result["stations"] = air_stations(cur, station_pollutant, at_dt, start_dt)
            else:
                if column:
                    result["grid"] = air_grid_profile(cur, column, period)
                if station_pollutant:
                    result["stations"] = air_stations_profile(cur, station_pollutant, period)
    finally:
        conn.close()

    return result


def air_grid_profile(cur, column, period):
    cur.execute(
        f"""
        SELECT p.lat, p.lng, g.{column}, g.first_time, g.last_time
        FROM air_grid_profile g
        JOIN air_grid_points p ON p.id = g.point_id
        WHERE g.time_window = %s
        """,
        (period,),
    )
    rows = cur.fetchall()
    if not rows:
        return {"message": "Nincs kiszámolt átlag (futtasd a refresh_profiles.py-t)."}
    return {
        "first": iso(min(r[3] for r in rows)),
        "last": iso(max(r[4] for r in rows)),
        "cells": [[lat, lng, value] for lat, lng, value, _, _ in rows],
    }


def air_grid_index(cur, period):
    cur.execute(
        """
        SELECT p.lat, p.lng, i.score, i.dominant, i.components
        FROM air_grid_index i
        JOIN air_grid_points p ON p.id = i.point_id
        WHERE i.time_window = %s
        """,
        (period,),
    )
    cells = cur.fetchall()
    if not cells:
        return {"message": "Nincs kiszámolt index (futtasd a refresh_profiles.py-t)."}

    cur.execute(
        "SELECT min(first_time), max(last_time) FROM air_grid_profile WHERE time_window = %s",
        (period,),
    )
    first, last = cur.fetchone()
    return {"first": iso(first), "last": iso(last), "cells": cells}


def air_stations_index(cur, period):
    cur.execute(
        """
        SELECT s.name, s.station_type, s.lat, s.lng, i.score, i.dominant, i.components
        FROM air_stations s
        LEFT JOIN air_station_index i ON i.station_id = s.id AND i.time_window = %s
        WHERE s.geom IS NOT NULL
        ORDER BY s.name
        """,
        (period,),
    )
    stations = cur.fetchall()

    cur.execute(
        """
        SELECT min(first_day), max(last_day)
        FROM air_station_profile
        WHERE time_window = %s
          AND pollutant IN (SELECT pollutant FROM air_index_thresholds)
        """,
        (period,),
    )
    first, last = cur.fetchone()
    if first is None:
        return {"message": "Nincs állomásadat az indexhez."}

    return {
        "first": first.isoformat(),
        "last": last.isoformat(),
        "stations": [
            {
                "name": name,
                "type": station_type,
                "lat": lat,
                "lng": lng,
                "value": score,
                "dominant": dominant,
                "all": components or {},
            }
            for name, station_type, lat, lng, score, dominant, components in stations
        ],
    }


@app.get("/api/air/thresholds")
def air_thresholds():
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pollutant, moderate, elevated, note FROM air_index_thresholds ORDER BY pollutant"
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return [
        {"pollutant": p, "moderate": m, "elevated": e, "note": n} for p, m, e, n in rows
    ]


def air_stations_profile(cur, pollutant, period):
    cur.execute(
        """
        SELECT s.name, s.station_type, s.lat, s.lng, sp.value, sp.first_day, sp.last_day
        FROM air_stations s
        LEFT JOIN air_station_profile sp
               ON sp.station_id = s.id AND sp.pollutant = %s AND sp.time_window = %s
        WHERE s.geom IS NOT NULL
        ORDER BY s.name
        """,
        (pollutant, period),
    )
    stations = cur.fetchall()

    cur.execute(
        """
        SELECT s.name, sp.pollutant, sp.value
        FROM air_station_profile sp
        JOIN air_stations s ON s.id = sp.station_id
        WHERE sp.time_window = %s AND s.geom IS NOT NULL
        """,
        (period,),
    )
    all_values = {}
    for name, station_pollutant, value in cur.fetchall():
        all_values.setdefault(name, {})[station_pollutant] = value

    first_days = [r[5] for r in stations if r[5]]
    last_days = [r[6] for r in stations if r[6]]
    if not first_days:
        return {"message": "Ehhez a mutatóhoz nincs állomásátlag."}

    return {
        "first": min(first_days).isoformat(),
        "last": max(last_days).isoformat(),
        "stations": [
            {
                "name": name,
                "type": station_type,
                "lat": lat,
                "lng": lng,
                "value": value,
                "all": all_values.get(name, {}),
            }
            for name, station_type, lat, lng, value, _, _ in stations
        ],
    }


def air_grid(cur, column, at_dt, start_dt, end_dt):
    if start_dt:
        cur.execute(
            f"""
            SELECT p.lat, p.lng, avg(h.{column})
            FROM air_quality_hourly h
            JOIN air_grid_points p ON p.id = h.point_id
            WHERE h.measurement_time >= %s AND h.measurement_time < %s
            GROUP BY p.id, p.lat, p.lng
            """,
            (start_dt, end_dt),
        )
        cells = cur.fetchall()
        if not cells:
            return {"message": "Ebben az intervallumban nincs modelladat."}
        return {"start": iso(start_dt), "end": iso(end_dt), "cells": cells}

    if at_dt is None:
        cur.execute("SELECT max(measurement_time) FROM air_quality_hourly")
    else:
        cur.execute(
            AIR_NEAREST_TIME_SQL,
            (at_dt - AIR_SNAPSHOT_TOLERANCE, at_dt + AIR_SNAPSHOT_TOLERANCE, at_dt),
        )
    row = cur.fetchone()
    measurement_time = row[0] if row else None
    if measurement_time is None:
        return {"message": "Ehhez az időponthoz nincs modelladat."}

    cur.execute(
        f"""
        SELECT p.lat, p.lng, h.{column}
        FROM air_quality_hourly h
        JOIN air_grid_points p ON p.id = h.point_id
        WHERE h.measurement_time = %s
        """,
        (measurement_time,),
    )
    return {"measurement_time": iso(measurement_time), "cells": cur.fetchall()}


def air_stations(cur, pollutant, at_dt, start_dt):
    if start_dt:
        day = start_dt.astimezone(LOCAL_TZ).date()
    elif at_dt:
        day = at_dt.astimezone(LOCAL_TZ).date()
    else:
        cur.execute("SELECT max(day) FROM air_station_daily WHERE pollutant = %s", (pollutant,))
        day = cur.fetchone()[0]
        if day is None:
            return {"message": "Ehhez a mutatóhoz nincs állomásadat."}

    cur.execute(STATIONS_SQL, (pollutant, day))
    stations = cur.fetchall()

    cur.execute(STATION_ALL_POLLUTANTS_SQL, (day,))
    all_values = {}
    for name, station_pollutant, value in cur.fetchall():
        all_values.setdefault(name, {})[station_pollutant] = value

    return {
        "day": day.isoformat(),
        "stations": [
            {
                "name": name,
                "type": station_type,
                "lat": lat,
                "lng": lng,
                "value": value,
                "all": all_values.get(name, {}),
            }
            for name, station_type, lat, lng, value in stations
        ],
    }


POI_CATEGORIES = [
    ("hospital", "Kórház"),
    ("clinic", "Rendelő / orvos"),
    ("school", "Iskola"),
    ("kindergarten", "Óvoda"),
    ("police", "Rendőrség"),
    ("metro", "Metróállomás"),
    ("rail", "Vasút / HÉV megálló"),
    ("tram", "Villamosmegálló"),
    ("bus", "Buszmegálló"),
]

POI_NEAR_SQL = """
    WITH p AS (
        SELECT ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326) AS g
    )
    SELECT c.category, n.name, n.dist, n.lat, n.lng, cnt.n
    FROM unnest(%(categories)s::text[]) AS c (category)
    CROSS JOIN p
    LEFT JOIN LATERAL (
        SELECT name, dist, lat, lng
        FROM (
            SELECT poi.name,
                   ST_Distance(poi.geom::geography, p.g::geography) AS dist,
                   ST_Y(poi.geom) AS lat, ST_X(poi.geom) AS lng
            FROM poi
            WHERE poi.category = c.category
            ORDER BY poi.geom <-> p.g
            LIMIT 10
        ) candidates
        ORDER BY dist
        LIMIT 1
    ) n ON true
    LEFT JOIN LATERAL (
        SELECT count(*) AS n
        FROM poi
        WHERE poi.category = c.category
          AND ST_DWithin(poi.geom::geography, p.g::geography, %(radius)s)
    ) cnt ON true
"""

PARKS_NEAR_SQL = """
    WITH c AS (
        SELECT ST_Buffer(ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography,
                         %(radius)s)::geometry AS circle,
               ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326) AS g
    )
    SELECT
        (SELECT coalesce(ST_Area(ST_Union(ST_Intersection(pk.geom, c.circle))::geography), 0)
         FROM parks pk WHERE ST_Intersects(pk.geom, c.circle))   AS park_area_m2,
        ST_Area(c.circle::geography)                               AS circle_area_m2,
        nearest.name, nearest.dist
    FROM c
    LEFT JOIN LATERAL (
        SELECT name, dist
        FROM (
            SELECT pk.name, ST_Distance(pk.geom::geography, c.g::geography) AS dist
            FROM parks pk
            ORDER BY pk.geom <-> c.g
            LIMIT 10
        ) candidates
        ORDER BY dist
        LIMIT 1
    ) nearest ON true
"""


@app.get("/api/poi/near")
def poi_near(lat: float, lng: float, radius: float = 1000):
    if not 100 <= radius <= 3000:
        raise HTTPException(400, "A sugár 100 és 3000 m között lehet.")

    params = {
        "lat": lat,
        "lng": lng,
        "radius": radius,
        "categories": [key for key, _ in POI_CATEGORIES],
    }
    labels = dict(POI_CATEGORIES)

    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(POI_NEAR_SQL, params)
            rows = cur.fetchall()
            cur.execute(PARKS_NEAR_SQL, params)
            park_area, circle_area, park_name, park_dist = cur.fetchone()
    finally:
        conn.close()

    categories = [
        {
            "category": category,
            "label": labels[category],
            "count_in_radius": count or 0,
            "nearest": None if dist is None else {
                "name": name,
                "distance_m": round(dist),
                "lat": plat,
                "lng": plng,
            },
        }
        for category, name, dist, plat, plng, count in rows
    ]

    return {
        "radius_m": radius,
        "categories": categories,
        "parks": {
            "share_of_circle": round(park_area / circle_area, 3) if circle_area else 0,
            "area_m2": round(park_area),
            "nearest": None if park_dist is None else {
                "name": park_name,
                "distance_m": round(park_dist),  # 0, ha a pont parkban van
            },
        },
        "source": "© OpenStreetMap közreműködők (ODbL)",
    }

NOISE_DIR = BASE_DIR.parent / "data" / "noise" / "web"
_noise_cache = {}


def noise_files():
    meta_path = NOISE_DIR / "meta.json"
    if not meta_path.exists():
        raise HTTPException(404, "Nincs zajréteg: futtasd a scripts/noise_maps.py-t.")
    mtime = meta_path.stat().st_mtime
    if _noise_cache.get("mtime") != mtime:
        import numpy as np

        _noise_cache.update(
            mtime=mtime,
            meta=json.loads(meta_path.read_text(encoding="utf-8")),
            classes=np.load(NOISE_DIR / "noise_classes.npy", mmap_mode="r"),
        )
    return _noise_cache["meta"], _noise_cache["classes"]


@app.get("/api/noise/meta")
def noise_meta():
    meta, _ = noise_files()
    return meta


@app.get("/api/noise/overlay.png")
def noise_overlay():
    noise_files()
    return FileResponse(NOISE_DIR / "overlay.png", media_type="image/png")


@app.get("/api/noise/at")
def noise_at(lat: float, lng: float):
    meta, classes = noise_files()
    row = int((meta["north"] - lat) / meta["pixel_lat"])
    col = int((lng - meta["west"]) / meta["pixel_lon"])
    if not (0 <= row < meta["height"] and 0 <= col < meta["width"]):
        return {"inside": False, "layers": []}

    labels = meta["band_labels"]
    layers = []
    for name, value in zip(meta["layers"], classes[:, row, col]):
        value = int(value)
        layers.append({
            "layer": name,
            "band": value if value < len(labels) else None,
            "label": labels[value] if value < len(labels) else None,
        })
    return {"inside": True, "layers": layers}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)
