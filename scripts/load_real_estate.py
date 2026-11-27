import argparse
import csv
import os
import re
import time

from db import connect
from osm_poi import _linestring, run_query

COLUMNS = [
    "house_price", "house_n",
    "condo_price", "condo_n",
    "panel_price", "panel_n",
    "total_price", "total_n",
    "total_rel_sd",
]
TOTAL_ROW = "együtt"
FILENAME = re.compile(r"(20\d\d)[ _]+-[ _]+(.+)$")

STREET_QUERY = """
[out:json][timeout:180];
(
{statements}
);
out geom;
"""


def read_text(path):
    for encoding in ("utf-8-sig", "cp1250"):
        try:
            with open(path, "r", encoding=encoding, newline="") as f:
                return f.read()
        except UnicodeDecodeError:
            continue
    raise ValueError(f"Cannot decode {path}")


def to_number(text):
    text = (text or "").strip().replace(",", ".")
    if not text:
        return None
    try:
        value = float(text)
    except ValueError:
        return None
    return int(value) if value.is_integer() else value


def parse_file(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    match = FILENAME.search(stem)
    if not match:
        raise ValueError(f"{path}: a fájlnévből nem olvasható ki az év és a hely")
    year, place = int(match.group(1)), match.group(2).strip()

    rows = []
    reader = csv.reader(read_text(path).splitlines(), delimiter=";")
    next(reader, None)
    for row in reader:
        if not row or not row[0].strip():
            continue
        street = row[0].strip()
        values = [to_number(v) for v in (row[1:10] + [""] * 9)[:9]]
        rows.append(("" if street == TOTAL_ROW else street, values))
    return year, place, rows


def match_area(place, area_keys):
    if place in area_keys:
        return place
    pattern = re.compile(
        "".join("." if ch == "_" else re.escape(ch) for ch in place), re.IGNORECASE
    )
    candidates = [key for key in area_keys if pattern.fullmatch(key)]
    return candidates[0] if len(candidates) == 1 else None


def overpass_string(text):
    return text.replace("\\", "\\\\").replace('"', '\\"')


def download_streets(conn, area_key, streets):
    from psycopg2.extras import execute_values

    with conn.cursor() as cur:
        cur.execute(
            "SELECT ST_YMin(e), ST_XMin(e), ST_YMax(e), ST_XMax(e) "
            "FROM (SELECT ST_Extent(geom) AS e FROM admin_areas WHERE area_key = %s) x",
            (area_key,),
        )
        south, west, north, east = cur.fetchone()

    bbox = f"{south},{west},{north},{east}"
    statements = "\n".join(
        f'  way["highway"]["name"="{overpass_string(s)}"]({bbox});' for s in streets
    )
    elements = run_query(STREET_QUERY.replace("{statements}", statements))

    ways = []
    for el in elements:
        if el.get("type") != "way":
            continue
        line = _linestring(el.get("geometry", []))
        name = el.get("tags", {}).get("name")
        if line and name:
            ways.append((name, "LINESTRING" + line))

    with conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE street_ways (name TEXT, wkt TEXT) ON COMMIT DROP")
        if ways:
            execute_values(cur, "INSERT INTO street_ways VALUES %s", ways, page_size=500)
        cur.execute("DELETE FROM real_estate_streets WHERE area_key = %s", (area_key,))
        cur.execute(
            """
            INSERT INTO real_estate_streets (area_key, street, geom)
            SELECT %(area)s, street, geom
            FROM (
                SELECT p.street,
                       ST_Multi(ST_CollectionExtract(
                           ST_Intersection(ST_Union(ST_GeomFromText(w.wkt, 4326)), a.geom), 2)) AS geom
                FROM street_ways w
                JOIN (SELECT DISTINCT street FROM real_estate_prices
                      WHERE area_key = %(area)s AND street <> '') p
                  ON lower(regexp_replace(w.name, '\\s+', ' ', 'g'))
                   = lower(regexp_replace(p.street, '\\s+', ' ', 'g'))
                JOIN admin_areas a ON a.area_key = %(area)s
                GROUP BY p.street, a.geom
            ) s
            WHERE geom IS NOT NULL AND NOT ST_IsEmpty(geom)
            """,
            {"area": area_key},
        )
        return cur.rowcount


def main():
    parser = argparse.ArgumentParser(description="Load KSH real estate price CSVs.")
    parser.add_argument("project_root")
    parser.add_argument("files", nargs="+")
    parser.add_argument("--refresh-streets", action="store_true",
                        help="a már letöltött utcákat is újra lekéri")
    args = parser.parse_args()

    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT area_key FROM admin_areas WHERE kind <> 'county'")
            area_keys = {r[0] for r in cur.fetchall()}
        if not area_keys:
            raise SystemExit("No boundaries loaded: run scripts/osm_boundaries.py first.")

        loaded, unmatched = [], []
        for path in sorted(args.files):
            year, place, rows = parse_file(path)
            area_key = match_area(place, area_keys)
            if area_key is None:
                unmatched.append(place)
                continue
            loaded.append((year, area_key, rows))

        if not loaded:
            raise SystemExit("None of the files matched a district or settlement.")

        from psycopg2.extras import execute_values

        with conn, conn.cursor() as cur:
            for year, area_key, rows in loaded:
                execute_values(
                    cur,
                    f"""
                    INSERT INTO real_estate_prices (year, area_key, street, {", ".join(COLUMNS)})
                    VALUES %s
                    ON CONFLICT (year, area_key, street) DO UPDATE SET
                        {", ".join(f"{c} = EXCLUDED.{c}" for c in COLUMNS)}
                    """,
                    [(year, area_key, street, *values) for street, values in rows],
                )

        with conn.cursor() as cur:
            cur.execute("SELECT DISTINCT area_key FROM real_estate_streets")
            have_streets = {r[0] for r in cur.fetchall()}

        print(f"{'terület':28s} {'év':>4s} {'utca':>5s} {'térképen':>8s}")
        for year, area_key, rows in loaded:
            streets = sorted({street for street, _ in rows if street})
            matched = "-"
            if streets and (args.refresh_streets or area_key not in have_streets):
                with conn:
                    matched = download_streets(conn, area_key, streets)
                time.sleep(3)
            elif streets:
                matched = "megvan"
            print(f"{area_key:28s} {year:4d} {len(streets):5d} {str(matched):>8s}")
    finally:
        conn.close()

    if unmatched:
        print("\nNem párosítható fájlok (a hely nincs a határok között, vagy nem egyértelmű):")
        for place in unmatched:
            print("  -", place)
    print("\nKész.")


if __name__ == "__main__":
    main()
