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


def resolve_measurement_time(cur, at_dt):
    """A legfrissebb mérés ideje, vagy a kért időponthoz legközelebbi (±30 perc).
    Visszaad: (időpont vagy None, hibaüzenet vagy None)."""
    if at_dt is None:
        cur.execute("SELECT max(measurement_time) FROM traffic_measurements")
    else:
        cur.execute(
            NEAREST_TIME_SQL,
            (at_dt - SNAPSHOT_TOLERANCE, at_dt + SNAPSHOT_TOLERANCE, at_dt),
        )
    row = cur.fetchone()
    measurement_time = row[0] if row else None
    if measurement_time is not None:
        return measurement_time, None
    if at_dt is None:
        return None, "Még nincs adat a traffic_measurements táblában."
    return None, "Ennek az időpontnak a ±30 perces környezetében nincs mérés."


def snapshot_view(at_dt, bbox, min_jam):
    conn = connect()
    try:
        with conn.cursor() as cur:
            measurement_time, message = resolve_measurement_time(cur, at_dt)
            if measurement_time is None:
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


POI_ITEMS_SQL = """
    WITH p AS (SELECT ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326) AS g)
    SELECT poi.category, poi.name, ST_Distance(poi.geom::geography, p.g::geography) AS dist,
           poi.osm_type, poi.osm_id
    FROM poi CROSS JOIN p
    WHERE ST_DWithin(poi.geom::geography, p.g::geography, %(radius)s)
    ORDER BY dist
"""

STOP_LINES_SQL = """
    WITH p AS (SELECT ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326) AS g)
    SELECT DISTINCT poi.osm_type, poi.osm_id, poi.category, r.ref
    FROM poi
    CROSS JOIN p
    JOIN transit_route_stops s
      ON s.geom && ST_Expand(poi.geom, 0.003)
     AND ST_DWithin(s.geom::geography, poi.geom::geography,
                    CASE WHEN poi.category IN ('bus', 'tram') THEN 60 ELSE 150 END)
    JOIN transit_routes r ON r.osm_id = s.route_id AND r.category = poi.category
    WHERE poi.category IN ('bus', 'tram', 'metro', 'rail')
      AND r.ref IS NOT NULL
      AND ST_DWithin(poi.geom::geography, p.g::geography, %(radius)s)
"""

MAX_LIST_ITEMS = 60


def line_sort_key(ref):
    """Természetes sorrend: 4, 7E, 9, 16, 105, 973, M2, H5 (számok számként)."""
    import re

    parts = re.findall(r"\d+|\D+", ref)
    return (not ref[0].isdigit(), [(0, int(p)) if p.isdigit() else (1, p) for p in parts])


def poi_items(cur, params):
    cur.execute(POI_ITEMS_SQL, params)
    rows = cur.fetchall()

    lines = {}
    cur.execute("SELECT to_regclass('transit_routes') IS NOT NULL")
    has_routes = cur.fetchone()[0]
    if has_routes:
        cur.execute(STOP_LINES_SQL, params)
        for osm_type, osm_id, category, ref in cur.fetchall():
            lines.setdefault((osm_type, osm_id, category), set()).add(ref)

    by_category = {}
    for category, name, dist, osm_type, osm_id in rows:
        groups = by_category.setdefault(category, {})
        key = (name or "").strip().lower() or None
        group = groups.setdefault(key, {"name": name, "distance_m": round(dist), "count": 0,
                                        "lines": set()})
        group["count"] += 1
        group["lines"] |= lines.get((osm_type, osm_id, category), set())

    result = {}
    for category, groups in by_category.items():
        items = sorted(groups.values(), key=lambda g: g["distance_m"])
        all_lines = set().union(*(g["lines"] for g in items))
        for g in items:
            g["lines"] = sorted(g["lines"], key=line_sort_key)
        result[category] = {
            "items": items[:MAX_LIST_ITEMS],
            "more": max(0, len(items) - MAX_LIST_ITEMS),
            "lines": sorted(all_lines, key=line_sort_key) if has_routes else None,
        }
    return result


@app.get("/api/poi/near")
def poi_near(lat: float, lng: float, radius: float = 1000):
    check_radius(radius)
    conn = connect()
    try:
        with conn.cursor() as cur:
            return poi_summary(cur, lat, lng, radius)
    finally:
        conn.close()


def check_radius(radius):
    if not 100 <= radius <= 3000:
        raise HTTPException(400, "A sugár 100 és 3000 m között lehet.")


def poi_summary(cur, lat, lng, radius):
    params = {
        "lat": lat,
        "lng": lng,
        "radius": radius,
        "categories": [key for key, _ in POI_CATEGORIES],
    }
    labels = dict(POI_CATEGORIES)

    cur.execute(POI_NEAR_SQL, params)
    rows = cur.fetchall()
    cur.execute(PARKS_NEAR_SQL, params)
    park_area, circle_area, park_name, park_dist = cur.fetchone()
    items = poi_items(cur, params)
    empty = {"items": [], "more": 0, "lines": None}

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
            **items.get(category, empty),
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


SIMPLIFY_DEG = 0.0002


def feature_collection(rows, keys):
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": json.loads(row[0]),
                "properties": dict(zip(keys, row[1:])),
            }
            for row in rows
        ],
    }


@app.get("/api/areas")
def admin_areas():
    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT ST_AsGeoJSON(ST_SimplifyPreserveTopology(geom, %s), 5), area_key, name, kind
                FROM admin_areas
                WHERE kind IN ('district', 'settlement')
                """,
                (SIMPLIFY_DEG,),
            )
            rows = cur.fetchall()
    finally:
        conn.close()
    return feature_collection(rows, ["area_key", "name", "kind"])


@app.get("/api/real-estate")
def real_estate(year: int | None = None):
    conn = connect()
    try:
        with conn.cursor() as cur:
            if year is None:
                cur.execute("SELECT max(year) FROM real_estate_prices")
                year = cur.fetchone()[0]
            if year is None:
                raise HTTPException(404, "Nincs lakásár-adat: futtasd a load_real_estate.py-t.")

            cur.execute(
                """
                SELECT ST_AsGeoJSON(ST_SimplifyPreserveTopology(a.geom, %s), 5),
                       a.area_key, a.name, p.total_price, p.total_n, p.total_rel_sd,
                       p.house_price, p.house_n, p.condo_price, p.condo_n, p.panel_price, p.panel_n
                FROM real_estate_prices p
                JOIN admin_areas a ON a.area_key = p.area_key
                WHERE p.year = %s AND p.street = ''
                """,
                (SIMPLIFY_DEG, year),
            )
            areas = cur.fetchall()

            cur.execute(
                """
                SELECT ST_AsGeoJSON(s.geom, 5),
                       s.street, s.area_key, p.total_price, p.total_n, p.total_rel_sd,
                       p.house_price, p.house_n, p.condo_price, p.condo_n, p.panel_price, p.panel_n
                FROM real_estate_prices p
                JOIN real_estate_streets s ON s.area_key = p.area_key AND s.street = p.street
                WHERE p.year = %s AND p.street <> ''
                """,
                (year,),
            )
            streets = cur.fetchall()
    finally:
        conn.close()

    price_keys = ["total_price", "total_n", "total_rel_sd",
                  "house_price", "house_n", "condo_price", "condo_n", "panel_price", "panel_n"]
    return {
        "year": year,
        "areas": feature_collection(areas, ["area_key", "name"] + price_keys),
        "streets": feature_collection(streets, ["street", "area_key"] + price_keys),
        "source": f"KSH Ingatlanadattár {year}; határok és utcák: © OpenStreetMap közreműködők",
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
    """Egy pont zajsávja forrásonként (Lden). None = ott nincs adat."""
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


CIRCLE_CTE = """
    c AS (
        SELECT ST_Buffer(ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography,
                         %(radius)s)::geometry AS g,
               ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326) AS pt
    )
"""

CIRCLE_SNAPSHOT_SQL = f"""
    WITH {CIRCLE_CTE},
    clipped AS (
        SELECT s.id, s.road,
               ST_CollectionExtract(ST_Intersection(s.geom, c.g), 2) AS geom
        FROM road_segments s, c
        WHERE ST_Intersects(s.geom, c.g)
    )
    SELECT ST_AsGeoJSON(ST_Multi(x.geom), 5), m.jam_factor, m.speed, m.free_flow, x.road,
           NULL::real, NULL::int, ST_Length(x.geom::geography)
    FROM clipped x
    JOIN traffic_measurements m ON m.segment_id = x.id
    WHERE m.measurement_time = %(time)s AND NOT ST_IsEmpty(x.geom)
"""

CIRCLE_INTERVAL_SQL = f"""
    WITH {CIRCLE_CTE},
    clipped AS (
        SELECT s.id, s.road,
               ST_CollectionExtract(ST_Intersection(s.geom, c.g), 2) AS geom
        FROM road_segments s, c
        WHERE ST_Intersects(s.geom, c.g)
    )
    SELECT ST_AsGeoJSON(ST_Multi(x.geom), 5),
           avg(m.jam_factor), avg(m.speed), avg(m.free_flow), x.road,
           max(m.jam_factor), count(*), ST_Length(x.geom::geography)
    FROM clipped x
    JOIN traffic_measurements m ON m.segment_id = x.id
    WHERE m.measurement_time >= %(start)s AND m.measurement_time < %(end)s
      AND NOT ST_IsEmpty(x.geom)
    GROUP BY x.id, x.road, x.geom
"""

CIRCLE_PROFILE_SQL = f"""
    WITH {CIRCLE_CTE},
    clipped AS (
        SELECT s.id,
               ST_Length(ST_CollectionExtract(ST_Intersection(s.geom, c.g), 2)::geography) AS len
        FROM road_segments s, c
        WHERE ST_Intersects(s.geom, c.g)
    )
    SELECT p.time_window,
           sum(x.len * p.avg_jam) / NULLIF(sum(x.len), 0),
           sum(x.len * p.avg_slowdown) FILTER (WHERE p.avg_slowdown IS NOT NULL)
               / NULLIF(sum(x.len) FILTER (WHERE p.avg_slowdown IS NOT NULL), 0),
           sum(x.len)
    FROM clipped x
    JOIN segment_traffic_profile p ON p.segment_id = x.id
    WHERE x.len > 0 AND p.avg_jam IS NOT NULL AND p.samples >= 12
    GROUP BY p.time_window
"""

TRAFFIC_WINDOWS = [
    ("weekday_am_peak", "Hétköznap 7–9"),
    ("weekday_pm_peak", "Hétköznap 16–18"),
    ("weekday_all", "Hétköznap egész nap"),
    ("weekend_all", "Hétvége"),
]

CIRCLE_AIR_GRID_SQL = """
    WITH p AS (SELECT ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326) AS g)
    SELECT ST_Distance(gp.geom::geography, p.g::geography), i.score, i.components
    FROM (
        SELECT gp.* FROM air_grid_points gp, p ORDER BY gp.geom <-> p.g LIMIT 4
    ) gp
    CROSS JOIN p
    JOIN air_grid_index i ON i.point_id = gp.id AND i.time_window = %(period)s
"""

CIRCLE_AIR_STATION_SQL = """
    WITH p AS (SELECT ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326) AS g)
    SELECT s.name, s.station_type, ST_Distance(s.geom::geography, p.g::geography) AS dist,
           i.score, i.dominant, i.components
    FROM air_stations s
    CROSS JOIN p
    JOIN air_station_index i ON i.station_id = s.id AND i.time_window = %(period)s
    WHERE s.geom IS NOT NULL
    ORDER BY dist
    LIMIT 1
"""

CIRCLE_AREAS_SQL = f"""
    WITH {CIRCLE_CTE}
    SELECT a.area_key, a.name, a.kind,
           ST_Area(ST_Intersection(a.geom, c.g)::geography) AS overlap_m2,
           ST_Intersects(a.geom, c.pt) AS contains_center,
           p.total_price, p.total_n
    FROM admin_areas a
    CROSS JOIN c
    LEFT JOIN real_estate_prices p
           ON p.area_key = a.area_key AND p.year = %(year)s AND p.street = ''
    WHERE a.kind IN ('district', 'settlement') AND ST_Intersects(a.geom, c.g)
    ORDER BY overlap_m2 DESC
"""

CIRCLE_STREETS_SQL = f"""
    WITH {CIRCLE_CTE}
    SELECT s.street, s.area_key, p.total_price, p.total_n
    FROM real_estate_streets s
    CROSS JOIN c
    JOIN real_estate_prices p
      ON p.area_key = s.area_key AND p.street = s.street AND p.year = %(year)s
    WHERE ST_Intersects(s.geom, c.g) AND p.total_price IS NOT NULL
    ORDER BY p.total_price DESC
"""

JAM_SLOW = 4
JAM_CONGESTED = 6

AIR_CATEGORIES = ["elfogadható", "közepes", "emelkedett"]


def air_category(score):
    return None if score is None else AIR_CATEGORIES[min(int(score), 2)]


@app.get("/api/circle")
def circle(
    lat: float,
    lng: float,
    radius: float = 1000,
    at: str | None = None,
    start: str | None = None,
    end: str | None = None,
    air_period: str = "last_365_days",
):
    check_radius(radius)
    if air_period not in AIR_PERIODS:
        raise HTTPException(400, f"Ismeretlen időszak: {air_period}")
    at_dt, start_dt, end_dt = parse_time_query(at, start, end)
    params = {"lat": lat, "lng": lng, "radius": radius}

    conn = connect()
    try:
        with conn.cursor() as cur:
            result = {
                "center": {"lat": lat, "lng": lng},
                "radius_m": radius,
                "traffic": circle_traffic(cur, params, at_dt, start_dt, end_dt),
                "noise": circle_noise(lat, lng, radius),
                "air": circle_air(cur, params, air_period),
                "poi": poi_summary(cur, lat, lng, radius),
                "real_estate": circle_real_estate(cur, params),
                "classification": circle_classes(cur, params),
                "crime": None,
            }
    finally:
        conn.close()
    return result


def circle_traffic(cur, params, at_dt, start_dt, end_dt):
    if start_dt:
        cur.execute(INTERVAL_INFO_SQL, (start_dt, end_dt))
        measurements, _, _ = cur.fetchone()
        info = {"mode": "interval", "start": iso(start_dt), "end": iso(end_dt),
                "measurements": measurements}
        if not measurements:
            return {**info, "segments": [], "message": "Ebben az intervallumban nincs mérés."}
        cur.execute(CIRCLE_INTERVAL_SQL, {**params, "start": start_dt, "end": end_dt})
    else:
        measurement_time, message = resolve_measurement_time(cur, at_dt)
        info = {"mode": "snapshot", "requested": iso(at_dt),
                "measurement_time": iso(measurement_time)}
        if measurement_time is None:
            return {**info, "segments": [], "message": message}
        cur.execute(CIRCLE_SNAPSHOT_SQL, {**params, "time": measurement_time})
    rows = cur.fetchall()

    segments = [
        [json.loads(geojson)["coordinates"], jam, speed, free_flow, road, max_jam, samples,
         round(length)]
        for geojson, jam, speed, free_flow, road, max_jam, samples, length in rows
    ]

    measured = [(length, jam, speed, ff) for _, jam, speed, ff, _, _, _, length in rows
                if jam is not None and length > 0]
    total = sum(length for length, *_ in measured)
    slowdown_rows = [(length, max(0.0, 1 - speed / ff)) for length, _, speed, ff in measured
                     if speed is not None and ff]
    slowdown_len = sum(length for length, _ in slowdown_rows)

    stats = None
    if total > 0:
        stats = {
            "road_length_km": round(total / 1000, 1),
            "avg_jam": round(sum(length * jam for length, jam, _, _ in measured) / total, 2),
            "avg_slowdown": round(sum(l * s for l, s in slowdown_rows) / slowdown_len, 3)
            if slowdown_len else None,
            "share_slow": round(sum(l for l, jam, _, _ in measured if jam >= JAM_SLOW) / total, 3),
            "share_congested": round(
                sum(l for l, jam, _, _ in measured if jam >= JAM_CONGESTED) / total, 3),
        }

    cur.execute(CIRCLE_PROFILE_SQL, params)
    profile = {row[0]: row[1:] for row in cur.fetchall()}
    typical = [
        {
            "window": key,
            "label": label,
            "avg_jam": None if key not in profile else round(profile[key][0], 2),
            "avg_slowdown": None if key not in profile or profile[key][1] is None
            else round(profile[key][1], 3),
        }
        for key, label in TRAFFIC_WINDOWS
    ]

    return {**info, "segments": segments, "stats": stats, "typical": typical,
            "message": None if segments else "A körben nincs mért útszakasz."}


M_PER_DEG_LAT = 110574.0


def m_per_deg_lon(lat):
    import math

    return 111320.0 * math.cos(math.radians(lat))


def noise_window(meta, lat, lng, radius):
    import math

    import numpy as np

    mx = m_per_deg_lon(lat)
    dlat, dlon = radius / M_PER_DEG_LAT, radius / mx
    py, px = meta["pixel_lat"], meta["pixel_lon"]

    r0 = max(0, math.floor((meta["north"] - (lat + dlat)) / py))
    r1 = min(meta["height"], math.ceil((meta["north"] - (lat - dlat)) / py))
    c0 = max(0, math.floor((lng - dlon - meta["west"]) / px))
    c1 = min(meta["width"], math.ceil((lng + dlon - meta["west"]) / px))
    if r0 >= r1 or c0 >= c1:
        return None

    row_lat = meta["north"] - (np.arange(r0, r1) + 0.5) * py
    col_lon = meta["west"] + (np.arange(c0, c1) + 0.5) * px
    dy = (row_lat - lat)[:, None] * M_PER_DEG_LAT
    dx = (col_lon - lng)[None, :] * mx
    return r0, r1, c0, c1, dx * dx + dy * dy <= radius * radius


def circle_noise(lat, lng, radius):
    import math

    try:
        meta, classes = noise_files()
    except HTTPException as err:
        return {"message": err.detail}

    window = noise_window(meta, lat, lng, radius)
    if window is None:
        return {"message": "A kör a zajtérkép területén kívül esik."}
    r0, r1, c0, c1, mask = window

    pixel_m2 = meta["pixel_lat"] * M_PER_DEG_LAT * meta["pixel_lon"] * m_per_deg_lon(lat)
    circle_pixels = max(int(mask.sum()), round(math.pi * radius * radius / pixel_m2))

    labels = meta["band_labels"]
    n_bands = len(labels)
    block = classes[:, r0:r1, c0:c1]

    combined = block[0][mask]
    counts = [int((combined == band).sum()) for band in range(n_bands)]
    known = sum(counts)
    if known == 0:
        return {"message": "A körben nincs zajadat."}

    band_55 = labels.index("55–60")
    band_65 = labels.index("65–70")
    sources = []
    for name, layer in zip(meta["layers"][1:], block[1:]):
        values = layer[mask]
        sources.append({
            "layer": name,
            "share_55": round(int(((values >= band_55) & (values < n_bands)).sum()) / circle_pixels, 3),
        })

    return {
        "bands": [
            {"label": label, "color": color, "share": round(count / circle_pixels, 3)}
            for label, color, count in zip(labels, meta["band_colors"], counts)
        ],
        "no_data": round(1 - known / circle_pixels, 3),
        "share_55": round(sum(counts[band_55:]) / circle_pixels, 3),
        "share_65": round(sum(counts[band_65:]) / circle_pixels, 3),
        "sources": sources,
        "overlay": {
            "north": meta["north"] - r0 * meta["pixel_lat"],
            "south": meta["north"] - r1 * meta["pixel_lat"],
            "west": meta["west"] + c0 * meta["pixel_lon"],
            "east": meta["west"] + c1 * meta["pixel_lon"],
        },
        "source": meta["source"],
    }


@app.get("/api/circle/noise.png")
def circle_noise_png(lat: float, lng: float, radius: float = 1000):
    import io
    import math

    import numpy as np
    from fastapi.responses import Response
    from PIL import Image

    check_radius(radius)
    meta, classes = noise_files()
    window = noise_window(meta, lat, lng, radius)
    if window is None:
        raise HTTPException(404, "A kör a zajtérkép területén kívül esik.")
    r0, r1, c0, c1, mask = window

    n_bands = len(meta["band_labels"])
    band = np.where(mask, classes[0, r0:r1, c0:c1], 0)
    band = np.where((band >= meta["display_min_band"]) & (band < n_bands), band, 0).astype(np.uint8)

    h = r1 - r0
    north = meta["north"] - r0 * meta["pixel_lat"]
    south = meta["north"] - r1 * meta["pixel_lat"]

    def merc(value):
        return math.log(math.tan(math.pi / 4 + math.radians(value) / 2))

    y_top, y_bottom = merc(north), merc(south)
    rows = np.empty(h, int)
    for i in range(h):
        y = y_top + (i + 0.5) / h * (y_bottom - y_top)
        row_lat = math.degrees(2 * math.atan(math.exp(y)) - math.pi / 2)
        rows[i] = min(h - 1, max(0, int((north - row_lat) / meta["pixel_lat"])))

    img = Image.fromarray(band[rows], mode="P")
    palette = [0, 0, 0]
    for i in range(1, 256):
        color = meta["band_colors"][i] if i < n_bands else "#000000"
        palette.extend(int(color[k:k + 2], 16) for k in (1, 3, 5))
    img.putpalette(palette)
    buffer = io.BytesIO()
    img.save(buffer, format="PNG", optimize=True, transparency=0)
    return Response(buffer.getvalue(), media_type="image/png",
                    headers={"Cache-Control": "max-age=86400"})


def circle_air(cur, params, period):
    cur.execute(CIRCLE_AIR_GRID_SQL, {**params, "period": period})
    points = cur.fetchall()

    model = None
    if points:
        weights = [1 / max(dist, 50.0) ** 2 for dist, _, _ in points]
        total = sum(weights)
        score = sum(w * s for w, (_, s, _) in zip(weights, points)) / total
        components = {}
        for pollutant in ("PM2.5", "PM10", "NO2"):
            pairs = [(w, float(c[pollutant])) for w, (_, _, c) in zip(weights, points)
                     if c and c.get(pollutant) is not None]
            if pairs:
                components[pollutant] = round(sum(w * v for w, v in pairs) / sum(w for w, _ in pairs), 1)
        model = {
            "score": round(score, 2),
            "category": air_category(score),
            "components": components,
            "nearest_point_m": round(min(dist for dist, _, _ in points)),
        }

    cur.execute(CIRCLE_AIR_STATION_SQL, {**params, "period": period})
    row = cur.fetchone()
    station = None
    if row:
        name, station_type, dist, score, dominant, components = row
        station = {
            "name": name,
            "type": station_type,
            "distance_m": round(dist),
            "score": None if score is None else round(score, 2),
            "category": air_category(score),
            "dominant": dominant,
            "components": components or {},
        }

    return {
        "period": period,
        "model": model,
        "station": station,
        "message": None if model or station else
        "Nincs kiszámolt levegőindex (futtasd a refresh_profiles.py-t).",
    }


def circle_real_estate(cur, params):
    cur.execute("SELECT max(year) FROM real_estate_prices")
    year = cur.fetchone()[0]
    if year is None:
        return {"message": "Nincs lakásár-adat."}
    params = {**params, "year": year}

    cur.execute(CIRCLE_AREAS_SQL, params)
    areas = cur.fetchall()
    cur.execute(CIRCLE_STREETS_SQL, params)
    streets = cur.fetchall()

    center = next((a for a in areas if a[4]), None)
    priced = [(overlap, price) for _, _, _, overlap, _, price, _ in areas if price is not None]
    covered = sum(overlap for overlap, _ in priced)
    all_overlap = sum(a[3] for a in areas)

    street_n = sum(n or 1 for _, _, _, n in streets)
    return {
        "year": year,
        "center_area": None if center is None else {
            "area_key": center[0], "name": center[1], "price": center[5], "n": center[6],
        },
        "area_avg": round(sum(o * p for o, p in priced) / covered) if covered else None,
        "area_coverage": round(covered / all_overlap, 3) if all_overlap else 0,
        "areas": [
            {"name": name, "price": price, "share": round(overlap / all_overlap, 3)}
            for _, name, _, overlap, _, price, _ in areas
        ] if all_overlap else [],
        "streets": {
            "count": len(streets),
            "avg": round(sum(p * (n or 1) for _, _, p, n in streets) / street_n) if streets else None,
            "min": min((p for _, _, p, _ in streets), default=None),
            "max": max((p for _, _, p, _ in streets), default=None),
            "list": [{"street": s, "price": p, "n": n} for s, _, p, n in streets[:8]],
        },
        "source": f"KSH Ingatlanadattár {year}",
    }


CLASSES_SQL = """
    SELECT ST_AsGeoJSON(h.geom, 5), c.hex_id, c.cluster
    FROM hex_class c
    JOIN hex_grid h ON h.id = c.hex_id
"""

CLASS_SUMMARY_SQL = """
    SELECT cluster, label, n_hex, profile, price_median, computed_at
    FROM class_summary ORDER BY cluster
"""

CIRCLE_CLASSES_SQL = f"""
    WITH {CIRCLE_CTE}
    SELECT c2.cluster,
           sum(ST_Area(ST_Intersection(h.geom, c.g)::geography)) AS m2,
           bool_or(ST_Intersects(h.geom, c.pt)) AS has_center
    FROM hex_grid h
    CROSS JOIN c
    LEFT JOIN hex_class c2 ON c2.hex_id = h.id
    WHERE ST_Intersects(h.geom, c.g)
    GROUP BY c2.cluster
"""


def class_summaries(cur):
    cur.execute(CLASS_SUMMARY_SQL)
    return [
        {"cluster": c, "label": label, "n_hex": n, "profile": profile,
         "price_median": price, "computed_at": iso(at)}
        for c, label, n, profile, price, at in cur.fetchall()
    ]


@app.get("/api/classes")
def classes():
    conn = connect()
    try:
        with conn.cursor() as cur:
            summary = class_summaries(cur)
            if not summary:
                raise HTTPException(404, "Nincs osztályozás: futtasd a scripts/classify.py-t.")
            cur.execute(CLASSES_SQL)
            rows = cur.fetchall()
            cur.execute("SELECT k FROM class_k_metrics WHERE chosen")
            chosen = cur.fetchone()
    finally:
        conn.close()
    return {
        "k": chosen[0] if chosen else len(summary),
        "classes": summary,
        "hexes": feature_collection(rows, ["hex_id", "cluster"]),
    }


def circle_classes(cur, params):
    cur.execute("SELECT to_regclass('class_summary') IS NOT NULL")
    if not cur.fetchone()[0]:
        return None
    summary = {s["cluster"]: s for s in class_summaries(cur)}
    if not summary:
        return None
    cur.execute(CIRCLE_CLASSES_SQL, params)
    rows = cur.fetchall()
    total = sum(m2 for _, m2, _ in rows) or 1
    center = next((c for c, _, has_center in rows if has_center), None)
    return {
        "center": None if center is None else {
            "cluster": center, "label": summary[center]["label"]},
        "shares": [
            {"cluster": c, "label": summary[c]["label"] if c in summary else None,
             "share": round(m2 / total, 3)}
            for c, m2, _ in sorted(rows, key=lambda r: -r[1])
        ],
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
