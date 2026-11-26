CREATE TABLE IF NOT EXISTS air_grid_points (
    id      SERIAL PRIMARY KEY,
    source  TEXT NOT NULL,
    lat     DOUBLE PRECISION NOT NULL,
    lng     DOUBLE PRECISION NOT NULL,
    geom    geometry(Point, 4326) NOT NULL,
    UNIQUE (source, lat, lng)
);

CREATE INDEX IF NOT EXISTS air_grid_points_geom_idx
    ON air_grid_points USING GIST (geom);

CREATE TABLE IF NOT EXISTS air_quality_hourly (
    point_id          INT NOT NULL REFERENCES air_grid_points (id),
    measurement_time  TIMESTAMPTZ NOT NULL,
    pm10              REAL,
    pm2_5             REAL,
    carbon_monoxide   REAL,
    nitrogen_dioxide  REAL,
    sulphur_dioxide   REAL,
    ozone             REAL,
    european_aqi      REAL,
    PRIMARY KEY (point_id, measurement_time)
);

CREATE INDEX IF NOT EXISTS air_quality_hourly_time_idx
    ON air_quality_hourly (measurement_time);
