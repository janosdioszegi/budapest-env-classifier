CREATE TABLE IF NOT EXISTS air_stations (
    id            SERIAL PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    address       TEXT,
    station_type  TEXT,
    lat           DOUBLE PRECISION,
    lng           DOUBLE PRECISION,
    geom          geometry(Point, 4326)
);

CREATE INDEX IF NOT EXISTS air_stations_geom_idx
    ON air_stations USING GIST (geom);

CREATE TABLE IF NOT EXISTS air_station_daily (
    station_id  INT NOT NULL REFERENCES air_stations (id),
    pollutant   TEXT NOT NULL,
    day         DATE NOT NULL,
    value       REAL NOT NULL,
    PRIMARY KEY (station_id, pollutant, day)
);

CREATE INDEX IF NOT EXISTS air_station_daily_day_idx
    ON air_station_daily (day);
