CREATE TABLE IF NOT EXISTS poi (
    osm_type  CHAR(1) NOT NULL,
    osm_id    BIGINT  NOT NULL,
    category  TEXT    NOT NULL,
    name      TEXT,
    geom      geometry(Point, 4326) NOT NULL,
    PRIMARY KEY (osm_type, osm_id, category)
);

CREATE INDEX IF NOT EXISTS poi_geom_idx ON poi USING GIST (geom);
CREATE INDEX IF NOT EXISTS poi_category_idx ON poi (category);

CREATE TABLE IF NOT EXISTS parks (
    osm_type  CHAR(1) NOT NULL,
    osm_id    BIGINT  NOT NULL,
    name      TEXT,
    area_m2   REAL,
    geom      geometry(MultiPolygon, 4326) NOT NULL,
    PRIMARY KEY (osm_type, osm_id)
);

CREATE INDEX IF NOT EXISTS parks_geom_idx ON parks USING GIST (geom);
