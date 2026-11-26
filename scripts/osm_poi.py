"""Közeli intézmények és parkok letöltése az OpenStreetMapből (Overpass API).
Forrás: © OpenStreetMap közreműködők, ODbL licenc.
"""
import os
import re
import sys
import time

import requests

from db import connect

OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
USER_AGENT = "terulet-osztalyozo/1.0 (szakdolgozat, Budapest)"

BBOX = (18.682251, 47.008353, 19.566650, 47.825142)

CATEGORIES = [
    ("hospital",     lambda t: t.get("amenity") == "hospital" or t.get("healthcare") == "hospital"),
    ("clinic",       lambda t: t.get("amenity") in ("clinic", "doctors")),
    ("school",       lambda t: t.get("amenity") == "school"),
    ("kindergarten", lambda t: t.get("amenity") == "kindergarten"),
    ("police",       lambda t: t.get("amenity") == "police"),
    ("metro",        lambda t: t.get("railway") == "station"
                               and (t.get("station") == "subway" or t.get("subway") == "yes")),
    ("rail",         lambda t: t.get("railway") in ("station", "halt")),
    ("tram",         lambda t: t.get("railway") == "tram_stop"),
    ("bus",          lambda t: t.get("highway") == "bus_stop"),
]


def overpass_bbox():
    west, south, east, north = BBOX
    return f"{south},{west},{north},{east}"


POI_QUERY = """
[out:json][timeout:300];
(
  nwr["amenity"="hospital"]({bbox});
  nwr["healthcare"="hospital"]({bbox});
  nwr["amenity"="clinic"]({bbox});
  nwr["amenity"="doctors"]({bbox});
  nwr["amenity"="school"]({bbox});
  nwr["amenity"="kindergarten"]({bbox});
  nwr["amenity"="police"]({bbox});
  nwr["railway"="station"]({bbox});
  nwr["railway"="halt"]({bbox});
  node["railway"="tram_stop"]({bbox});
  node["highway"="bus_stop"]({bbox});
);
out center tags;
"""

PARK_WAY_QUERY = """
[out:json][timeout:300];
way["leisure"="park"]({bbox});
out geom;
"""

PARK_RELATION_QUERY = """
[out:json][timeout:300];
relation["leisure"="park"]({bbox});
out geom;
"""


def overpass_urls():
    from dotenv import load_dotenv

    load_dotenv()
    custom = os.getenv("OVERPASS_URL")
    return ([custom] if custom else []) + [u for u in OVERPASS_URLS if u != custom]


def run_query(query):
    data = query.format(bbox=overpass_bbox())
    urls = overpass_urls()
    attempts = 6
    for attempt in range(1, attempts + 1):
        url = urls[(attempt - 1) % len(urls)]
        host = url.split("/")[2]
        try:
            response = requests.post(
                url, data={"data": data},
                headers={"User-Agent": USER_AGENT}, timeout=(10, 400),
            )
        except requests.RequestException as e:
            status = type(e).__name__
        else:
            if response.ok:
                result = response.json()
                remark = result.get("remark")
                if not remark:
                    return result.get("elements", [])
                status = f"incomplete result ({remark[:120]})"
            elif response.status_code not in (429, 502, 503, 504):
                response.raise_for_status()
            else:
                status = f"HTTP {response.status_code}"

        if attempt == attempts:
            break
        wait = 10 if attempt % len(urls) else 60 * (attempt // len(urls))
        print(f"  {host}: {status}, next try in {wait} s (attempt {attempt}/{attempts})")
        time.sleep(wait)
    raise RuntimeError("Overpass: all servers failed; try again later.")

CLINIC_NAME = re.compile(r"háziorvos|körzet|rendelő|fogorvos|gyermekorvos", re.IGNORECASE)
HOSPITAL_NAME = re.compile(r"kórház", re.IGNORECASE)


def parse_pois(elements):
    """[(osm_type, osm_id, category, name, lng, lat)]"""
    rows = []
    for el in elements:
        tags = el.get("tags", {})
        category = next((name for name, match in CATEGORIES if match(tags)), None)
        if category is None:
            continue
        name = tags.get("name") or ""
        if category == "hospital" and CLINIC_NAME.search(name) and not HOSPITAL_NAME.search(name):
            category = "clinic"
        if el["type"] == "node":
            lat, lng = el.get("lat"), el.get("lon")
        else:
            center = el.get("center") or {}
            lat, lng = center.get("lat"), center.get("lon")
        if lat is None or lng is None:
            continue
        rows.append((el["type"][0], el["id"], category, tags.get("name"), lng, lat))
    return list({(r[0], r[1], r[2]): r for r in rows}.values())


def _linestring(points):
    coords = [(p["lon"], p["lat"]) for p in points if p and "lon" in p and "lat" in p]
    if len(coords) < 2:
        return None
    return "(" + ",".join(f"{lng} {lat}" for lng, lat in coords) + ")"


def parse_parks(elements):
    rows = []
    for el in elements:
        if el["type"] == "way":
            parts = [_linestring(el.get("geometry", []))]
        elif el["type"] == "relation":
            parts = [
                _linestring(member.get("geometry", []))
                for member in el.get("members", [])
                if member.get("type") == "way" and member.get("role") in ("outer", "")
            ]
        else:
            continue
        parts = [p for p in parts if p]
        if not parts:
            continue
        wkt = "MULTILINESTRING(" + ",".join(parts) + ")"
        rows.append((el["type"][0], el["id"], el.get("tags", {}).get("name"), wkt))
    return rows


def load(conn, pois, parks):
    from psycopg2.extras import execute_values

    with conn.cursor() as cur:
        cur.execute("DELETE FROM poi")
        execute_values(
            cur,
            "INSERT INTO poi (osm_type, osm_id, category, name, geom) VALUES %s",
            pois,
            template="(%s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))",
            page_size=2000,
        )

        cur.execute("CREATE TEMP TABLE parks_raw (osm_type CHAR(1), osm_id BIGINT, name TEXT, wkt TEXT) ON COMMIT DROP")
        execute_values(cur, "INSERT INTO parks_raw VALUES %s", parks, page_size=500)
        cur.execute("DELETE FROM parks")
        cur.execute(
            """
            INSERT INTO parks (osm_type, osm_id, name, area_m2, geom)
            SELECT osm_type, osm_id, name, ST_Area(g::geography), g
            FROM (
                SELECT osm_type, osm_id, name,
                       ST_Multi(ST_CollectionExtract(
                           ST_MakeValid(ST_BuildArea(ST_GeomFromText(wkt, 4326))), 3)) AS g
                FROM parks_raw
            ) built
            WHERE g IS NOT NULL AND NOT ST_IsEmpty(g)
            ON CONFLICT (osm_type, osm_id) DO NOTHING
            """
        )
        cur.execute("SELECT count(*), coalesce(sum(area_m2), 0) FROM parks")
        park_count, park_area = cur.fetchone()

        cur.execute("SELECT category, count(*) FROM poi GROUP BY category ORDER BY category")
        per_category = cur.fetchall()

    return per_category, park_count, park_area


def main():
    if len(sys.argv) < 2:
        raise SystemExit("Usage: osm_poi.py <PROJECT_ROOT>")

    print("Downloading institutions from Overpass…")
    pois = parse_pois(run_query(POI_QUERY))
    print(f"  {len(pois)} institutions")

    time.sleep(5)

    print("Downloading parks (simple outlines) from Overpass…")
    park_ways = parse_parks(run_query(PARK_WAY_QUERY))
    print(f"  {len(park_ways)} park outlines")

    time.sleep(5)

    print("Downloading parks (multi-part, e.g. Városliget) from Overpass…")
    raw_relations = run_query(PARK_RELATION_QUERY)
    park_relations = parse_parks(raw_relations)
    print(f"  {len(park_relations)} multi-part parks (of {len(raw_relations)} returned)")

    parks = park_ways + park_relations

    if len(pois) < 100 or len(park_ways) < 50 or len(park_relations) < 5:
        raise SystemExit(
            f"Suspiciously few results ({len(pois)} institutions, {len(park_ways)} park outlines, "
            f"{len(park_relations)} multi-part parks); keeping the existing data."
        )

    conn = connect()
    try:
        with conn:
            per_category, park_count, park_area = load(conn, pois, parks)
    finally:
        conn.close()

    for category, count in per_category:
        print(f"  {category:13s} {count}")
    print(f"  parks         {park_count} ({park_area / 1e6:.1f} km²)")
    print("Done.")


if __name__ == "__main__":
    main()
