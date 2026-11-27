import csv
import os
import sys

from db import connect


def read_names(path):
    with open(path, encoding="utf-8") as f:
        lines = [line for line in f if not line.startswith("#")]
    return [row["name"].strip() for row in csv.DictReader(lines) if row["name"].strip()]


def main():
    if len(sys.argv) < 2:
        raise SystemExit("Usage: study_area.py <PROJECT_ROOT>")
    names = read_names(os.path.join(sys.argv[1], "data", "reference", "agglomeration.csv"))

    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT area_key FROM admin_areas WHERE kind = 'district'")
            districts = [r[0] for r in cur.fetchall()]
            cur.execute(
                "SELECT area_key FROM admin_areas WHERE kind = 'settlement' AND area_key = ANY(%s)",
                (names,),
            )
            found = {r[0] for r in cur.fetchall()}
            missing = [n for n in names if n not in found]

            if len(districts) != 23:
                raise SystemExit(f"{len(districts)} kerület van az admin_areas-ban, 23 kellene "
                                 "(futtasd az osm_boundaries.py-t).")
            if missing:
                print(f"FIGYELEM: {len(missing)} település nincs az admin_areas-ban: "
                      + ", ".join(missing))

            members = sorted(districts) + sorted(found)
            cur.execute(
                """
                INSERT INTO study_area (id, geom, members)
                SELECT 1, ST_Multi(ST_Union(geom)), %s
                FROM admin_areas WHERE area_key = ANY(%s)
                ON CONFLICT (id) DO UPDATE
                    SET geom = EXCLUDED.geom, members = EXCLUDED.members, created_at = now()
                """,
                (members, members),
            )

            cur.execute(
                """
                UPDATE hex_grid h
                SET in_study_area = ST_Intersects(ST_Centroid(h.geom), s.geom)
                FROM study_area s
                """
            )
            cur.execute(
                "SELECT count(*) FILTER (WHERE in_study_area), count(*) FROM hex_grid"
            )
            inside, total = cur.fetchone()
            cur.execute(
                """
                WITH grid AS (SELECT ST_Union(geom) AS geom FROM hex_grid)
                SELECT ST_Area(s.geom::geography) / 1e6,
                       ST_Area(ST_Intersection(s.geom, grid.geom)::geography) / 1e6
                FROM study_area s, grid
                """
            )
            area_km2, covered_km2 = cur.fetchone()
        conn.commit()
    finally:
        conn.close()

    print(f"Vizsgálati terület: 23 kerület + {len(found)} település, {area_km2:.0f} km²")
    print(f"A rács ebből {covered_km2:.0f} km²-t fed le ({covered_km2 / area_km2:.1%}); "
          "a többi a forgalmi bboxon kívül van.")
    print(f"Hatszögek a területen: {inside} / {total}")


if __name__ == "__main__":
    main()
