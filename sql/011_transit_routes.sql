CREATE TABLE IF NOT EXISTS transit_routes (
    osm_id    BIGINT PRIMARY KEY,
    category  TEXT NOT NULL,
    route     TEXT NOT NULL,
    ref       TEXT,
    name      TEXT,
    "from"    TEXT,
    "to"      TEXT,
    operator  TEXT,
    colour    TEXT
);

CREATE TABLE IF NOT EXISTS transit_route_stops (
    route_id  BIGINT NOT NULL REFERENCES transit_routes (osm_id) ON DELETE CASCADE,
    node_id   BIGINT NOT NULL,
    role      TEXT NOT NULL,
    geom      geometry(Point, 4326) NOT NULL,
    PRIMARY KEY (route_id, node_id, role)
);

CREATE INDEX IF NOT EXISTS transit_route_stops_geom_idx ON transit_route_stops USING GIST (geom);
