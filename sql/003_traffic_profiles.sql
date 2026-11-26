-- Jellemző forgalmi értékek szakaszonként és hatszögenként.
-- Materializált nézetek: naponta egyszer frissülnek
-- (scripts/refresh_profiles.py, az Airflow karbantartó DAG-jából).
--
-- Időablakok budapesti helyi idő szerint:
--   weekday_am_peak  hétköznap 7:00–8:59
--   weekday_pm_peak  hétköznap 16:00–17:59
--   weekday_all      hétköznap egész nap
--   weekend_all      hétvége egész nap
-- Az utolsó 90 nap méréseiből számol (gördülő ablak).
--
-- avg_slowdown a régi congestion_index helyett: 1 - sebesség / szabad sebesség,
-- 0 = szabad áramlás, 1 = áll a forgalom.

-- 1. Melyik szakasz mekkora hosszban esik melyik hatszögbe.
CREATE MATERIALIZED VIEW IF NOT EXISTS segment_hex_overlap AS
SELECT segment_id, hex_id, length_m
FROM (
    SELECT s.id AS segment_id,
           h.id AS hex_id,
           ST_Length(
               ST_CollectionExtract(ST_Intersection(s.geom, h.geom), 2)::geography
           ) AS length_m
    FROM road_segments s
    JOIN hex_grid h ON ST_Intersects(s.geom, h.geom)
) x
WHERE length_m > 0;

CREATE UNIQUE INDEX IF NOT EXISTS segment_hex_overlap_uq
    ON segment_hex_overlap (segment_id, hex_id);

-- 2. Szakaszonkénti átlagok időablakonként.
CREATE MATERIALIZED VIEW IF NOT EXISTS segment_traffic_profile AS
WITH m AS (
    SELECT segment_id,
           jam_factor,
           CASE
               WHEN free_flow > 0 AND speed IS NOT NULL
               THEN GREATEST(0, 1 - speed / free_flow)
           END AS slowdown,
           extract(isodow FROM measurement_time AT TIME ZONE 'Europe/Budapest') < 6 AS is_weekday,
           extract(hour   FROM measurement_time AT TIME ZONE 'Europe/Budapest')     AS hr
    FROM traffic_measurements
    WHERE measurement_time >= now() - interval '90 days'
)
SELECT m.segment_id,
       tw.time_window,
       avg(m.jam_factor) AS avg_jam,
       avg(m.slowdown)   AS avg_slowdown,
       count(*)          AS samples
FROM m
CROSS JOIN LATERAL (VALUES
    ('weekday_am_peak', m.is_weekday AND m.hr IN (7, 8)),
    ('weekday_pm_peak', m.is_weekday AND m.hr IN (16, 17)),
    ('weekday_all',     m.is_weekday),
    ('weekend_all',     NOT m.is_weekday)
) AS tw (time_window, matches)
WHERE tw.matches
GROUP BY m.segment_id, tw.time_window;

CREATE UNIQUE INDEX IF NOT EXISTS segment_traffic_profile_uq
    ON segment_traffic_profile (segment_id, time_window);

-- 3. Hatszögenkénti, szakaszhosszal súlyozott átlag.
-- Csak azok a szakaszok számítanak, amelyeknek az adott ablakban
-- legalább 12 mérésük van, hogy pár véletlen minta ne torzítson.
CREATE MATERIALIZED VIEW IF NOT EXISTS hex_traffic_profile AS
SELECT o.hex_id,
       p.time_window,
       sum(o.length_m * p.avg_jam) / sum(o.length_m) AS avg_jam,
       sum(o.length_m * p.avg_slowdown) FILTER (WHERE p.avg_slowdown IS NOT NULL)
           / NULLIF(sum(o.length_m) FILTER (WHERE p.avg_slowdown IS NOT NULL), 0)
           AS avg_slowdown,
       sum(o.length_m) AS road_length_m,
       count(*)        AS segments
FROM segment_hex_overlap o
JOIN segment_traffic_profile p ON p.segment_id = o.segment_id
WHERE p.avg_jam IS NOT NULL
  AND p.samples >= 12
GROUP BY o.hex_id, p.time_window;

CREATE UNIQUE INDEX IF NOT EXISTS hex_traffic_profile_uq
    ON hex_traffic_profile (hex_id, time_window);
