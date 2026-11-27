import csv
import os
import re
import sys
from datetime import date

from db import connect

HEADER = re.compile(r"^(?P<station>.+?)\s+(?P<pollutant>\S+)\s+\((?P<unit>[^)]+)\)$")
DAY = re.compile(r"^(\d{4}-\d{2}-\d{2})")
UNIT_FACTORS = {
    "ug/m3": 1.0,
    "µg/m3": 1.0,
    "μg/m3": 1.0,
    "mg/m3": 1000.0,
}


def read_text(path):
    for encoding in ("utf-8-sig", "cp1250"):
        try:
            with open(path, "r", encoding=encoding, newline="") as f:
                return f.read()
        except UnicodeDecodeError:
            continue
    raise ValueError(f"Cannot decode {path}")


def normalize_pollutant(name):
    return name.upper().replace(",", ".")


def parse_value(text):
    text = text.strip().replace(",", ".")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def parse_file(path):
    rows = list(csv.reader(read_text(path).splitlines(), delimiter=";"))
    if not rows:
        return {}, [f"{path}: empty file"]

    warnings = []
    columns = []
    for header in rows[0][1:]:
        match = HEADER.match(header.strip())
        if not match:
            warnings.append(f"{os.path.basename(path)}: unrecognised column '{header}', skipped")
            columns.append(None)
            continue
        unit = match["unit"].strip().lower()
        factor = UNIT_FACTORS.get(unit)
        if factor is None:
            warnings.append(f"{os.path.basename(path)}: unknown unit '{unit}' in '{header}', skipped")
            columns.append(None)
            continue
        columns.append((match["station"].strip(), normalize_pollutant(match["pollutant"]), factor))

    values = {}
    for row in rows[1:]:
        if not row:
            continue
        day_match = DAY.match(row[0].strip())
        if not day_match:
            continue
        day = date.fromisoformat(day_match.group(1))

        cells = row[1:]
        if len(cells) != len(columns):
            warnings.append(
                f"{os.path.basename(path)} {day}: {len(cells)} values for {len(columns)} columns"
            )
        for column, cell in zip(columns, cells):
            if column is None:
                continue
            value = parse_value(cell)
            if value is None:
                continue
            station, pollutant, factor = column
            values[(station, pollutant, day)] = value * factor

    return values, warnings


def sync_stations(cur, project_root):
    path = os.path.join(project_root, "data", "reference", "air_stations.csv")
    if not os.path.exists(path):
        print("No reference/air_stations.csv, station metadata not updated.")
        return

    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f, delimiter=";"):
            name = row["name"].strip()
            if not name:
                continue
            lat = parse_value(row.get("lat") or "")
            lng = parse_value(row.get("lng") or "")
            cur.execute(
                """
                INSERT INTO air_stations (name, address, station_type, lat, lng, geom)
                VALUES (%(name)s, %(address)s, %(type)s, %(lat)s, %(lng)s,
                        CASE WHEN %(lat)s IS NOT NULL AND %(lng)s IS NOT NULL
                             THEN ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326) END)
                ON CONFLICT (name) DO UPDATE SET
                    address = EXCLUDED.address,
                    station_type = EXCLUDED.station_type,
                    lat = EXCLUDED.lat,
                    lng = EXCLUDED.lng,
                    geom = EXCLUDED.geom
                """,
                {
                    "name": name,
                    "address": (row.get("address") or "").strip() or None,
                    "type": (row.get("station_type") or "").strip() or None,
                    "lat": lat,
                    "lng": lng,
                },
            )


def main():
    if len(sys.argv) < 3:
        raise SystemExit("Usage: load_met_csv.py <PROJECT_ROOT> <file.csv> [<file.csv> ...]")

    project_root, paths = sys.argv[1], sys.argv[2:]

    values = {}
    for path in paths:
        file_values, warnings = parse_file(path)
        for warning in warnings:
            print("WARNING:", warning)
        print(f"{os.path.basename(path)}: {len(file_values)} daily values")
        values.update(file_values)

    if not values:
        raise SystemExit("No values found in the given files.")

    from psycopg2.extras import execute_values

    conn = connect()
    try:
        with conn, conn.cursor() as cur:
            sync_stations(cur, project_root)
            stations = sorted({station for station, _, _ in values})
            execute_values(
                cur,
                "INSERT INTO air_stations (name) VALUES %s ON CONFLICT (name) DO NOTHING",
                [(s,) for s in stations],
            )

            cur.execute("SELECT name, id, geom IS NOT NULL FROM air_stations")
            info = {name: (sid, has_geom) for name, sid, has_geom in cur.fetchall()}

            execute_values(
                cur,
                """
                INSERT INTO air_station_daily (station_id, pollutant, day, value) VALUES %s
                ON CONFLICT (station_id, pollutant, day) DO UPDATE SET value = EXCLUDED.value
                """,
                [(info[s][0], p, d, v) for (s, p, d), v in values.items()],
                page_size=5000,
            )
    finally:
        conn.close()

    pollutants = sorted({p for _, p, _ in values})
    days = sorted({d for _, _, d in values})
    print(f"Loaded {len(values)} values: {len(stations)} stations, "
          f"pollutants {', '.join(pollutants)}, {days[0]} .. {days[-1]}")

    missing = [s for s in stations if not info[s][1]]
    if missing:
        print("No coordinates yet (fill in reference/air_stations.csv, then rerun):")
        for s in missing:
            print("  -", s)


if __name__ == "__main__":
    main()
