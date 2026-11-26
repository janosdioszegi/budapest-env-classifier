CREATE TABLE IF NOT EXISTS hex_grid (
    id    SERIAL PRIMARY KEY,
    geom  geometry(Polygon, 4326) NOT NULL
);

INSERT INTO hex_grid (geom)
SELECT ST_Transform(h.geom, 4326)
FROM ST_HexagonGrid(
        620,
        ST_Transform(
            ST_MakeEnvelope(18.682251, 47.008353, 19.566650, 47.825142, 4326),
            23700
        )
     ) AS h
WHERE NOT EXISTS (SELECT 1 FROM hex_grid);

CREATE INDEX IF NOT EXISTS hex_grid_geom_idx
    ON hex_grid USING GIST (geom);
