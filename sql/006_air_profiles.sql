CREATE MATERIALIZED VIEW IF NOT EXISTS air_grid_profile AS
WITH h AS (
    SELECT *,
           extract(month FROM measurement_time AT TIME ZONE 'Europe/Budapest') AS mon,
           measurement_time >= now() - interval '365 days' AS recent
    FROM air_quality_hourly
)
SELECT h.point_id,
       tw.time_window,
       avg(h.pm10)             AS pm10,
       avg(h.pm2_5)            AS pm2_5,
       avg(h.carbon_monoxide)  AS carbon_monoxide,
       avg(h.nitrogen_dioxide) AS nitrogen_dioxide,
       avg(h.sulphur_dioxide)  AS sulphur_dioxide,
       avg(h.ozone)            AS ozone,
       avg(h.european_aqi)     AS european_aqi,
       count(*)                AS hours,
       min(h.measurement_time) AS first_time,
       max(h.measurement_time) AS last_time
FROM h
CROSS JOIN LATERAL (VALUES
    ('all',           true),
    ('last_365_days', h.recent),
    ('winter_half',   h.mon IN (10, 11, 12, 1, 2, 3)),
    ('summer_half',   h.mon BETWEEN 4 AND 9)
) AS tw (time_window, matches)
WHERE tw.matches
GROUP BY h.point_id, tw.time_window;

CREATE UNIQUE INDEX IF NOT EXISTS air_grid_profile_uq
    ON air_grid_profile (point_id, time_window);

CREATE MATERIALIZED VIEW IF NOT EXISTS air_station_profile AS
WITH d AS (
    SELECT station_id, pollutant, day, value,
           extract(month FROM day) AS mon,
           day >= current_date - 365 AS recent
    FROM air_station_daily
)
SELECT d.station_id,
       d.pollutant,
       tw.time_window,
       avg(d.value) AS value,
       count(*)     AS days,
       min(d.day)   AS first_day,
       max(d.day)   AS last_day
FROM d
CROSS JOIN LATERAL (VALUES
    ('all',           true),
    ('last_365_days', d.recent),
    ('winter_half',   d.mon IN (10, 11, 12, 1, 2, 3)),
    ('summer_half',   d.mon BETWEEN 4 AND 9)
) AS tw (time_window, matches)
WHERE tw.matches
GROUP BY d.station_id, d.pollutant, tw.time_window;

CREATE UNIQUE INDEX IF NOT EXISTS air_station_profile_uq
    ON air_station_profile (station_id, pollutant, time_window);
