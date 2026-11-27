import sys

from db import connect
from osm_poi import run_query

ROUTE_CATEGORY = {
    "bus": "bus",
    "trolleybus": "bus",
    "tram": "tram",
    "subway": "metro",
    "light_rail": "rail",   # HÉV
    "train": "rail",
}

ROUTES_QUERY = """
[out:json][timeout:300];
rel["type"="route"]["route"~"^(bus|trolleybus|tram|subway|light_rail|train)$"]({bbox})->.r;
.r out body;
node(r.r)->.n;
.n out skel;
"""

STOP_ROLES = ("stop", "platform")

MIN_ROUTES = 200


def parse(elements):
    nodes = {el["id"]: (el["lon"], el["lat"]) for el in elements if el["type"] == "node"}
    routes, stops = [], []
    for el in elements:
        if el["type"] != "relation":
            continue
        tags = el.get("tags", {})
        route = tags.get("route")
        if route not in ROUTE_CATEGORY:
            continue
        routes.append((
            el["id"], ROUTE_CATEGORY[route], route, tags.get("ref"), tags.get("name"),
            tags.get("from"), tags.get("to"), tags.get("operator"), tags.get("colour"),
        ))
        seen = set()
        for member in el.get("members", []):
            role = member.get("role", "")
            if member["type"] != "node" or not role.startswith(STOP_ROLES):
                continue
            key = (member["ref"], role)
            if member["ref"] in nodes and key not in seen:
                seen.add(key)
                lon, lat = nodes[member["ref"]]
                stops.append((el["id"], member["ref"], role, lon, lat))
    return routes, stops


def load(routes, stops):
    from psycopg2.extras import execute_values

    conn = connect()
    try:
        with conn.cursor() as cur:
            cur.execute("TRUNCATE transit_route_stops, transit_routes")
            execute_values(
                cur,
                'INSERT INTO transit_routes (osm_id, category, route, ref, name, "from", "to", '
                "operator, colour) VALUES %s",
                routes, page_size=1000,
            )
            execute_values(
                cur,
                "INSERT INTO transit_route_stops (route_id, node_id, role, geom) VALUES %s",
                stops,
                template="(%s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))",
                page_size=5000,
            )
            cur.execute(
                "SELECT route, count(*), count(DISTINCT ref) FROM transit_routes "
                "GROUP BY route ORDER BY count(*) DESC"
            )
            counts = cur.fetchall()
        conn.commit()
    finally:
        conn.close()
    return counts


def main():
    if len(sys.argv) < 2:
        raise SystemExit("Usage: osm_routes.py <PROJECT_ROOT>")

    print("Downloading transit routes (this can take a few minutes)…")
    routes, stops = parse(run_query(ROUTES_QUERY))
    if len(routes) < MIN_ROUTES:
        raise SystemExit(f"Only {len(routes)} routes downloaded, looks incomplete; not loading.")

    counts = load(routes, stops)
    print(f"Loaded {len(routes)} route directions with {len(stops)} stop members:")
    for route, n, refs in counts:
        print(f"  {route:11s} {n:5d} irány, {refs:4d} járatszám")


if __name__ == "__main__":
    main()
