CREATE EXTENSION IF NOT EXISTS postgis;

CREATE TABLE IF NOT EXISTS road_segments (
    id         BIGSERIAL PRIMARY KEY,
    geom_hash  TEXT NOT NULL UNIQUE,
    road       TEXT NOT NULL,
    length_m   REAL,
    geom       geometry(MultiLineString, 4326) NOT NULL
);

CREATE INDEX IF NOT EXISTS road_segments_geom_idx
    ON road_segments USING GIST (geom);

CREATE TABLE IF NOT EXISTS traffic_measurements (
    segment_id        BIGINT NOT NULL REFERENCES road_segments (id),
    measurement_time  TIMESTAMPTZ NOT NULL,
    speed             REAL,
    free_flow         REAL,
    jam_factor        REAL,
    confidence        REAL,
    PRIMARY KEY (segment_id, measurement_time)
);

CREATE INDEX IF NOT EXISTS traffic_measurements_time_idx
    ON traffic_measurements (measurement_time);
