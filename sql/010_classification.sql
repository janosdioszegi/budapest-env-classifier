CREATE TABLE IF NOT EXISTS study_area (
    id         INT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    geom       geometry(MultiPolygon, 4326) NOT NULL,
    members    TEXT[] NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE hex_grid ADD COLUMN IF NOT EXISTS in_study_area BOOLEAN NOT NULL DEFAULT false;
CREATE INDEX IF NOT EXISTS hex_grid_study_idx ON hex_grid (in_study_area);

CREATE TABLE IF NOT EXISTS hex_features (
    hex_id            INT PRIMARY KEY REFERENCES hex_grid (id),
    jam_peak          REAL,
    jam_weekday       REAL,
    road_density      REAL,
    noise_55          REAL,
    noise_65          REAL,
    noise_coverage    REAL,
    air_score         REAL,
    dist_transit      REAL,
    dist_rail_metro   REAL,
    transit_stops     INT,
    dist_services     REAL,
    park_share        REAL,
    price             REAL,
    excluded_reason   TEXT
);

CREATE TABLE IF NOT EXISTS hex_class (
    hex_id    INT PRIMARY KEY REFERENCES hex_grid (id),
    cluster   INT NOT NULL,
    distance  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS class_summary (
    cluster       INT PRIMARY KEY,
    label         TEXT NOT NULL,
    n_hex         INT NOT NULL,
    profile       JSONB NOT NULL,
    z_profile     JSONB NOT NULL,
    price_median  REAL,
    price_n       INT,
    computed_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS class_k_metrics (
    k                  INT PRIMARY KEY,
    inertia            REAL,
    silhouette         REAL,
    davies_bouldin     REAL,
    calinski_harabasz  REAL,
    stability_ari      REAL,
    chosen             BOOLEAN NOT NULL DEFAULT false
);
