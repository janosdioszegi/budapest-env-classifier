CREATE TABLE IF NOT EXISTS air_index_thresholds (
    pollutant  TEXT PRIMARY KEY,
    moderate   REAL NOT NULL,
    elevated   REAL NOT NULL,
    note       TEXT
);

INSERT INTO air_index_thresholds (pollutant, moderate, elevated, note) VALUES
    ('PM2.5', 10, 25, 'EU éves határérték: 2030-tól 10, jelenleg 25'),
    ('PM10',  20, 40, 'EU éves határérték: 2030-tól 20, jelenleg 40'),
    ('NO2',   20, 40, 'EU éves határérték: 2030-tól 20, jelenleg 40')
ON CONFLICT (pollutant) DO NOTHING;

CREATE MATERIALIZED VIEW IF NOT EXISTS air_grid_index AS
WITH v AS (
    SELECT g.point_id, g.time_window, x.pollutant, x.value, t.moderate, t.elevated
    FROM air_grid_profile g
    CROSS JOIN LATERAL (VALUES
        ('PM2.5', g.pm2_5),
        ('PM10',  g.pm10),
        ('NO2',   g.nitrogen_dioxide)
    ) AS x (pollutant, value)
    JOIN air_index_thresholds t ON t.pollutant = x.pollutant
    WHERE x.value IS NOT NULL
),
s AS (
    SELECT *,
           CASE
               WHEN value < moderate THEN value / moderate
               WHEN value < elevated THEN 1 + (value - moderate) / (elevated - moderate)
               ELSE 2 + (value - elevated) / (elevated - moderate)
           END AS score
    FROM v
)
SELECT point_id,
       time_window,
       max(score)                                     AS score,
       LEAST(floor(max(score)), 2)::int               AS category,
       (array_agg(pollutant ORDER BY score DESC))[1]  AS dominant,
       jsonb_object_agg(pollutant, round(value::numeric, 1)) AS components
FROM s
GROUP BY point_id, time_window;

CREATE UNIQUE INDEX IF NOT EXISTS air_grid_index_uq
    ON air_grid_index (point_id, time_window);

CREATE MATERIALIZED VIEW IF NOT EXISTS air_station_index AS
WITH s AS (
    SELECT sp.station_id, sp.time_window, sp.pollutant, sp.value,
           CASE
               WHEN sp.value < t.moderate THEN sp.value / t.moderate
               WHEN sp.value < t.elevated THEN 1 + (sp.value - t.moderate) / (t.elevated - t.moderate)
               ELSE 2 + (sp.value - t.elevated) / (t.elevated - t.moderate)
           END AS score
    FROM air_station_profile sp
    JOIN air_index_thresholds t ON t.pollutant = sp.pollutant
    WHERE sp.value IS NOT NULL
)
SELECT station_id,
       time_window,
       max(score)                                     AS score,
       LEAST(floor(max(score)), 2)::int               AS category,
       (array_agg(pollutant ORDER BY score DESC))[1]  AS dominant,
       jsonb_object_agg(pollutant, round(value::numeric, 1)) AS components
FROM s
GROUP BY station_id, time_window;

CREATE UNIQUE INDEX IF NOT EXISTS air_station_index_uq
    ON air_station_index (station_id, time_window);
