import re
import sys
import time

from db import connect
from osm_poi import _linestring, run_query

BIG_BBOX = "46.80,18.55,48.10,20.20"

COUNTY_QUERY = """
[out:json][timeout:300];
relation["boundary"="administrative"]["admin_level"="6"]["name"~"^(Budapest|Pest (vár)?megye)$"]({bbox});
out geom;
"""

LEVEL_QUERY = """
[out:json][timeout:300];
relation["boundary"="administrative"]["admin_level"="{level}"]({bbox});
out geom;
"""

ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
DISTRICT_NAME = re.compile(r"([IVXLC]+)\.\s*kerület", re.IGNORECASE)


def roman_to_int(text):
    total = 0
    for i, ch in enumerate(text):
        value = ROMAN[ch]
        total += -value if i + 1 < len(text) and ROMAN[text[i + 1]] > value else value
    return total


def district_key(name):
    match = DISTRICT_NAME.search(name or "")
    if not match:
        return None
    number = roman_to_int(match.group(1).upper())
    return f"Budapest {number:02d}. kerület" if 1 <= number <= 23 else None


def outline_wkt(element):
    parts = [
        _linestring(member.get("geometry", []))
        for member in element.get("members", [])
        if member.get("type") == "way" and member.get("role") in ("outer", "")
    ]
    parts = [p for p in parts if p]
    return "MULTILINESTRING(" + ",".join(parts) + ")" if parts else None


def collect(elements, kind):
    rows = []
    for el in elements:
        name = el.get("tags", {}).get("name")
        wkt = outline_wkt(el)
        if not name or not wkt:
            continue
        if kind == "district":
            key = district_key(name)
            if key is None:
                continue
        elif kind == "settlement":
            if name == "Budapest":
                continue
            key = name
        else:
            key = name
        rows.append((key, name, kind, el["id"], wkt))
    return rows


def load(conn, rows):
    from psycopg2.extras import execute_values

    with conn.cursor() as cur:
        cur.execute(
            "CREATE TEMP TABLE admin_raw (area_key TEXT, name TEXT, kind TEXT, osm_id BIGINT, wkt TEXT) "
            "ON COMMIT DROP"
        )
        execute_values(cur, "INSERT INTO admin_raw VALUES %s", rows, page_size=200)
        cur.execute(
            """
            CREATE TEMP TABLE admin_built ON COMMIT DROP AS
            SELECT area_key, name, kind, osm_id,
                   ST_Multi(ST_CollectionExtract(
                       ST_MakeValid(ST_BuildArea(ST_GeomFromText(wkt, 4326))), 3)) AS geom
            FROM admin_raw
            """
        )
        cur.execute("DELETE FROM admin_built WHERE geom IS NULL OR ST_IsEmpty(geom)")

        cur.execute("SELECT count(*) FROM admin_built WHERE kind = 'county'")
        if cur.fetchone()[0] > 0:
            cur.execute(
                """
                DELETE FROM admin_built b
                WHERE b.kind <> 'county'
                  AND NOT EXISTS (
                      SELECT 1 FROM admin_built c
                      WHERE c.kind = 'county'
                        AND ST_Contains(c.geom, ST_PointOnSurface(b.geom))
                  )
                """
            )
        else:
            print("  WARNING: no county outline found, keeping every area in the bounding box.")

        cur.execute(
            """
            DELETE FROM admin_built b
            USING admin_built other
            WHERE b.area_key = other.area_key
              AND ST_Area(b.geom) < ST_Area(other.geom)
            """
        )

        cur.execute("DELETE FROM admin_areas")
        cur.execute(
            """
            INSERT INTO admin_areas (area_key, name, kind, osm_id, geom)
            SELECT DISTINCT ON (area_key) area_key, name, kind, osm_id, geom
            FROM admin_built
            ORDER BY area_key, osm_id
            """
        )
        cur.execute("SELECT kind, count(*) FROM admin_areas GROUP BY kind ORDER BY kind")
        return cur.fetchall()


def main():
    if len(sys.argv) < 2:
        raise SystemExit("Usage: osm_boundaries.py <PROJECT_ROOT>")

    rows = []
    print("Downloading Budapest and Pest county outlines…")
    rows += collect(run_query(COUNTY_QUERY.replace("{bbox}", BIG_BBOX)), "county")
    print(f"  {sum(1 for r in rows if r[2] == 'county')} county outlines")

    for level, kind, label in (("9", "district", "Budapest districts"), ("8", "settlement", "settlements")):
        time.sleep(5)
        print(f"Downloading {label}…")
        found = collect(
            run_query(LEVEL_QUERY.replace("{level}", level).replace("{bbox}", BIG_BBOX)), kind
        )
        print(f"  {len(found)} {label}")
        rows += found

    districts = sum(1 for r in rows if r[2] == "district")
    if districts < 23:
        raise SystemExit(f"Only {districts} Budapest districts found (expected 23); keeping existing data.")

    conn = connect()
    try:
        with conn:
            counts = load(conn, rows)
    finally:
        conn.close()

    for kind, count in counts:
        print(f"  {kind:11s} {count}")
    print("Done.")


if __name__ == "__main__":
    main()
