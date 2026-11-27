CREATE TABLE IF NOT EXISTS admin_areas (
    area_key  TEXT PRIMARY KEY,
    name      TEXT NOT NULL,
    kind      TEXT NOT NULL,
    osm_id    BIGINT NOT NULL,
    geom      geometry(MultiPolygon, 4326) NOT NULL
);

CREATE INDEX IF NOT EXISTS admin_areas_geom_idx ON admin_areas USING GIST (geom);
CREATE INDEX IF NOT EXISTS admin_areas_kind_idx ON admin_areas (kind);

CREATE TABLE IF NOT EXISTS real_estate_prices (
    year          INT  NOT NULL,
    area_key      TEXT NOT NULL,
    street        TEXT NOT NULL DEFAULT '',
    house_price   REAL,  house_n  INT,
    condo_price   REAL,  condo_n  INT,
    panel_price   REAL,  panel_n  INT,
    total_price   REAL,  total_n  INT,
    total_rel_sd  REAL,
    PRIMARY KEY (year, area_key, street)
);

CREATE TABLE IF NOT EXISTS real_estate_streets (
    area_key  TEXT NOT NULL,
    street    TEXT NOT NULL,
    geom      geometry(MultiLineString, 4326) NOT NULL,
    PRIMARY KEY (area_key, street)
);

CREATE INDEX IF NOT EXISTS real_estate_streets_geom_idx ON real_estate_streets USING GIST (geom);
