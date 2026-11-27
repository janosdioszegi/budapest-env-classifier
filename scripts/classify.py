import argparse
import csv
import json
import os

import numpy as np

from db import connect

SEED = 42
K_RANGE = range(3, 11)
STABILITY_RUNS = 10
STABILITY_FRACTION = 0.8
MIN_STABILITY = 0.8
MIN_NOISE_COVERAGE = 0.5

FEATURES = [
    ("jam_peak", "traffic", None),
    ("jam_weekday", "traffic", None),
    ("road_density", "traffic", "log1p"),
    ("noise_55", "noise", None),
    ("noise_65", "noise", None),
    ("air_score", "air", None),
    ("dist_transit", "transit", "log1p"),
    ("dist_rail_metro", "transit", "log1p"),
    ("transit_stops", "transit", "log1p"),
    ("dist_services", "services", "log1p"),
    ("park_share", "green", None),
]

GROUP_WEIGHTS = {"traffic": 1, "noise": 1, "air": 1, "transit": 1, "services": 1, "green": 1}

GROUP_SCORES = {
    "traffic": [("jam_peak", 1), ("jam_weekday", 1), ("road_density", 1)],
    "noise": [("noise_55", 1), ("noise_65", 1)],
    "air": [("air_score", 1)],
    "transit": [("dist_transit", -1), ("dist_rail_metro", -1), ("transit_stops", 1)],
    "services": [("dist_services", -1)],
    "green": [("park_share", 1)],
}
GROUP_WORDS = {
    "traffic": ("forgalmas", "kis forgalmú"),
    "noise": ("zajos", "csendes"),
    "air": ("szennyezettebb levegő", "tisztább levegő"),
    "transit": ("jó tömegközlekedés", "gyenge tömegközlekedés"),
    "services": ("közeli szolgáltatások", "távoli szolgáltatások"),
    "green": ("parkos", "kevés park"),
}
LABEL_THRESHOLD = 0.4

URBANITY = [("road_density", 1), ("transit_stops", 1), ("dist_transit", -1),
            ("dist_services", -1), ("noise_55", 1)]

TRANSIT = ["bus", "tram", "metro", "rail"]


def nearest_sql(categories):
    cats = ", ".join(f"'{c}'" for c in categories)
    return f"""(
        SELECT min(ST_Distance(x.geom::geography, h.c::geography))
        FROM (SELECT geom FROM poi WHERE category IN ({cats})
              ORDER BY geom <-> h.c LIMIT 10) x
    )"""


FEATURES_SQL = f"""
    WITH h AS (
        SELECT id, geom, ST_Centroid(geom) AS c, ST_Area(geom::geography) AS m2
        FROM hex_grid WHERE in_study_area
    ),
    tr AS (
        SELECT hex_id,
               avg(avg_jam) FILTER (WHERE time_window IN ('weekday_am_peak', 'weekday_pm_peak'))
                   AS jam_peak,
               max(avg_jam) FILTER (WHERE time_window = 'weekday_all') AS jam_weekday,
               max(road_length_m) FILTER (WHERE time_window = 'weekday_all') AS road_m
        FROM hex_traffic_profile
        GROUP BY hex_id
    ),
    price_year AS (SELECT max(year) AS y FROM real_estate_prices)
    SELECT h.id, ST_AsGeoJSON(h.geom), ST_Y(h.c), ST_X(h.c),
           tr.jam_peak, tr.jam_weekday,
           coalesce(tr.road_m, 0) / 1000 / (h.m2 / 1e6) AS road_density,
           {nearest_sql(TRANSIT)} AS dist_transit,
           {nearest_sql(["metro", "rail"])} AS dist_rail_metro,
           (SELECT count(*) FROM poi
            WHERE category IN ({", ".join(f"'{c}'" for c in TRANSIT)})
              AND ST_Intersects(poi.geom, h.geom)) AS transit_stops,
           {nearest_sql(["school"])} AS dist_school,
           {nearest_sql(["kindergarten"])} AS dist_kindergarten,
           {nearest_sql(["clinic", "hospital"])} AS dist_clinic,
           LEAST(1, (SELECT coalesce(ST_Area(ST_Union(ST_Intersection(pk.geom, h.geom))::geography), 0)
                     FROM parks pk WHERE ST_Intersects(pk.geom, h.geom)) / h.m2) AS park_share,
           (SELECT p.total_price
            FROM admin_areas a
            JOIN real_estate_prices p ON p.area_key = a.area_key AND p.street = ''
                                     AND p.year = (SELECT y FROM price_year)
            WHERE a.kind IN ('district', 'settlement') AND ST_Intersects(a.geom, h.c)
            LIMIT 1) AS price
    FROM h
    LEFT JOIN tr ON tr.hex_id = h.id
    ORDER BY h.id
"""

AIR_SQL = """
    SELECT p.lat, p.lng, i.score
    FROM air_grid_index i
    JOIN air_grid_points p ON p.id = i.point_id
    WHERE i.time_window = 'last_365_days' AND i.score IS NOT NULL
"""


def points_in_polygon(x, y, ring):
    inside = np.zeros(x.shape, bool)
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        crosses = (y1 > y) != (y2 > y)
        with np.errstate(divide="ignore", invalid="ignore"):
            x_cross = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
        inside ^= crosses & (x < x_cross)
    return inside


def noise_features(root, geometries):
    web = os.path.join(root, "data", "noise", "web")
    meta_path = os.path.join(web, "meta.json")
    if not os.path.exists(meta_path):
        print("FIGYELEM: nincs zajréteg (noise_maps.py), a zaj mutatók üresek lesznek.")
        return [(None, None, 0.0)] * len(geometries)

    with open(meta_path, encoding="utf-8") as f:
        meta = json.load(f)
    combined = np.load(os.path.join(web, "noise_classes.npy"), mmap_mode="r")[0]
    labels = meta["band_labels"]
    n_bands, b55, b65 = len(labels), labels.index("55–60"), labels.index("65–70")
    px, py = meta["pixel_lon"], meta["pixel_lat"]

    result = []
    for geometry in geometries:
        ring = geometry["coordinates"][0]
        xs, ys = [p[0] for p in ring], [p[1] for p in ring]
        r0 = max(0, int((meta["north"] - max(ys)) / py))
        r1 = min(meta["height"], int((meta["north"] - min(ys)) / py) + 1)
        c0 = max(0, int((min(xs) - meta["west"]) / px))
        c1 = min(meta["width"], int((max(xs) - meta["west"]) / px) + 1)

        lon_c = meta["west"] + (np.arange(int((min(xs) - meta["west"]) / px),
                                          int((max(xs) - meta["west"]) / px) + 1) + 0.5) * px
        lat_c = meta["north"] - (np.arange(int((meta["north"] - max(ys)) / py),
                                           int((meta["north"] - min(ys)) / py) + 1) + 0.5) * py
        gx, gy = np.meshgrid(lon_c, lat_c)
        total = int(points_in_polygon(gx, gy, ring).sum())

        if r0 >= r1 or c0 >= c1 or total == 0:
            result.append((None, None, 0.0))
            continue
        lon = meta["west"] + (np.arange(c0, c1) + 0.5) * px
        lat = meta["north"] - (np.arange(r0, r1) + 0.5) * py
        gx, gy = np.meshgrid(lon, lat)
        values = np.asarray(combined[r0:r1, c0:c1])[points_in_polygon(gx, gy, ring)]
        known = values[values < n_bands]
        coverage = len(known) / total
        if len(known) == 0:
            result.append((None, None, 0.0))
            continue
        result.append((float((known >= b55).mean()), float((known >= b65).mean()), coverage))
    return result


def air_features(cur, lats, lngs):
    cur.execute(AIR_SQL)
    grid = np.array(cur.fetchall(), float)
    if len(grid) == 0:
        print("FIGYELEM: nincs levegőindex (refresh_profiles.py), az air_score üres lesz.")
        return [None] * len(lats)
    lats, lngs = np.asarray(lats), np.asarray(lngs)
    dy = (lats[:, None] - grid[None, :, 0]) * 110574.0
    dx = (lngs[:, None] - grid[None, :, 1]) * 111320.0 * np.cos(np.radians(lats))[:, None]
    dist = np.hypot(dx, dy)
    nearest = np.argsort(dist, axis=1)[:, :4]
    d = np.maximum(np.take_along_axis(dist, nearest, axis=1), 50.0)
    w = 1 / d ** 2
    return list((w * grid[nearest, 2]).sum(axis=1) / w.sum(axis=1))


def compute_features(cur, root):
    print("Mutatók számolása (ez pár percig tarthat)…")
    cur.execute(FEATURES_SQL)
    rows = cur.fetchall()
    if not rows:
        raise SystemExit("Nincs hatszög a vizsgálati területen: futtasd a study_area.py-t.")

    geometries = [json.loads(r[1]) for r in rows]
    noise = noise_features(root, geometries)
    air = air_features(cur, [r[2] for r in rows], [r[3] for r in rows])

    features = []
    for row, (n55, n65, coverage), air_score in zip(rows, noise, air):
        (hex_id, _, _, _, jam_peak, jam_weekday, road_density, dist_transit, dist_rail_metro,
         transit_stops, d_school, d_kinder, d_clinic, park_share, price) = row

        if not road_density:
            jam_peak = jam_peak or 0.0
            jam_weekday = jam_weekday or 0.0

        dists = [d for d in (d_school, d_kinder, d_clinic) if d is not None]
        dist_services = float(np.exp(np.mean(np.log(np.maximum(dists, 1.0))))) \
            if len(dists) == 3 else None

        if coverage < MIN_NOISE_COVERAGE:
            n55 = n65 = None

        f = {
            "hex_id": hex_id,
            "jam_peak": jam_peak, "jam_weekday": jam_weekday, "road_density": road_density,
            "noise_55": n55, "noise_65": n65, "noise_coverage": coverage,
            "air_score": air_score,
            "dist_transit": dist_transit, "dist_rail_metro": dist_rail_metro,
            "transit_stops": transit_stops, "dist_services": dist_services,
            "park_share": park_share, "price": price,
        }
        missing = [name for name, _, _ in FEATURES if f[name] is None]
        f["excluded_reason"] = ("hiányzik: " + ", ".join(missing)) if missing else None
        features.append(f)
    return features


COLUMNS = ["hex_id", "jam_peak", "jam_weekday", "road_density", "noise_55", "noise_65",
           "noise_coverage", "air_score", "dist_transit", "dist_rail_metro", "transit_stops",
           "dist_services", "park_share", "price", "excluded_reason"]


def db_value(value):
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and np.isnan(value):
        return None
    return value


def save_features(cur, features):
    from psycopg2.extras import execute_values

    cur.execute("TRUNCATE hex_class, hex_features")
    execute_values(
        cur,
        f"INSERT INTO hex_features ({', '.join(COLUMNS)}) VALUES %s",
        [tuple(db_value(f[c]) for c in COLUMNS) for f in features],
        page_size=2000,
    )


# --- 2. Skálázás -------------------------------------------------------------------

def scale(features):
    usable = [f for f in features if f["excluded_reason"] is None]
    ids = [f["hex_id"] for f in usable]
    raw = np.array([[float(f[name]) for name, _, _ in FEATURES] for f in usable])

    x = raw.copy()
    for j, (_, _, transform) in enumerate(FEATURES):
        if transform == "log1p":
            x[:, j] = np.log1p(x[:, j])
    std = x.std(axis=0)
    std[std == 0] = 1
    z = np.clip((x - x.mean(axis=0)) / std, -3, 3)

    group_size = {}
    for _, group, _ in FEATURES:
        group_size[group] = group_size.get(group, 0) + 1
    weights = np.array([np.sqrt(GROUP_WEIGHTS[group] / group_size[group])
                        for _, group, _ in FEATURES])
    return ids, raw, z * weights, z


def evaluate_k(x):
    from sklearn.cluster import KMeans
    from sklearn.metrics import (adjusted_rand_score, calinski_harabasz_score,
                                 davies_bouldin_score, silhouette_score)

    rng = np.random.default_rng(SEED)
    metrics = []
    for k in K_RANGE:
        model = KMeans(n_clusters=k, n_init=20, random_state=SEED).fit(x)
        labels = model.labels_
        aris = []
        for run in range(STABILITY_RUNS):
            idx = rng.choice(len(x), int(len(x) * STABILITY_FRACTION), replace=False)
            sub = KMeans(n_clusters=k, n_init=5, random_state=SEED + run + 1).fit(x[idx])
            aris.append(adjusted_rand_score(labels, sub.predict(x)))
        metrics.append({
            "k": k,
            "inertia": float(model.inertia_),
            "silhouette": float(silhouette_score(x, labels, sample_size=min(5000, len(x)),
                                                 random_state=SEED)),
            "davies_bouldin": float(davies_bouldin_score(x, labels)),
            "calinski_harabasz": float(calinski_harabasz_score(x, labels)),
            "stability_ari": float(np.mean(aris)),
        })
        m = metrics[-1]
        print(f"  k={k:2d}  inertia {m['inertia']:9.0f}  sziluett {m['silhouette']:.3f}  "
              f"DB {m['davies_bouldin']:.3f}  CH {m['calinski_harabasz']:8.0f}  "
              f"stabilitás {m['stability_ari']:.3f}")
    return metrics


def choose_k(metrics):
    stable = [m for m in metrics if m["stability_ari"] >= MIN_STABILITY]
    if stable:
        return max(stable, key=lambda m: m["silhouette"])["k"]
    print(f"FIGYELEM: egyik k sem éri el a {MIN_STABILITY} stabilitást, a legstabilabbat veszem.")
    return max(metrics, key=lambda m: m["stability_ari"])["k"]


def group_scores(z_row):
    names = [name for name, _, _ in FEATURES]
    return {
        group: float(np.mean([sign * z_row[names.index(name)] for name, sign in items]))
        for group, items in GROUP_SCORES.items()
    }


def make_label(scores):
    top = sorted(scores.items(), key=lambda item: -abs(item[1]))
    words = [GROUP_WORDS[group][0 if value > 0 else 1]
             for group, value in top[:3] if abs(value) >= LABEL_THRESHOLD]
    if not words:
        return "Átlagos"
    text = ", ".join(words)
    return text[0].upper() + text[1:]


def final_clustering(x, z, k):
    from sklearn.cluster import KMeans

    model = KMeans(n_clusters=k, n_init=50, random_state=SEED).fit(x)
    names = [name for name, _, _ in FEATURES]

    def urbanity(c):
        zc = z[model.labels_ == c].mean(axis=0)
        return np.mean([sign * zc[names.index(name)] for name, sign in URBANITY])

    order = sorted(range(k), key=lambda c: -urbanity(c))
    remap = {old: new + 1 for new, old in enumerate(order)}
    labels = np.array([remap[c] for c in model.labels_])
    distances = np.linalg.norm(x - model.cluster_centers_[model.labels_], axis=1)
    return labels, distances


def validate_price(features_by_id, ids, labels):
    from scipy.stats import kruskal

    groups = {}
    for hex_id, c in zip(ids, labels):
        price = features_by_id[hex_id]["price"]
        if price is not None:
            groups.setdefault(int(c), []).append(float(price))
    samples = [v for v in groups.values() if len(v) >= 5]
    if len(samples) < 2:
        print("Lakásár-validáció: kevés árazott hatszög, kihagyva.")
        return groups
    h, p = kruskal(*samples)
    n = sum(len(v) for v in samples)
    print(f"Lakásár-validáció (Kruskal–Wallis): H = {h:.1f}, p = {p:.2g}, "
          f"ε² = {h / (n - 1):.3f}, {n} hatszög árral")
    print("  Megjegyzés: az ár kerület/település szintű, így egy terület hatszögei azonos árat "
          "kapnak; a p-érték emiatt optimista, az ε² (hatásméret) a beszédesebb.")
    return groups


def save_results(cur, ids, labels, distances, raw, z, metrics, k, price_groups):
    from psycopg2.extras import execute_values

    names = [name for name, _, _ in FEATURES]
    cur.execute("TRUNCATE hex_class, class_summary, class_k_metrics")
    execute_values(
        cur,
        "INSERT INTO hex_class (hex_id, cluster, distance) VALUES %s",
        [(int(h), int(c), float(d)) for h, c, d in zip(ids, labels, distances)],
        page_size=2000,
    )
    execute_values(
        cur,
        """INSERT INTO class_k_metrics (k, inertia, silhouette, davies_bouldin,
               calinski_harabasz, stability_ari, chosen) VALUES %s""",
        [(m["k"], m["inertia"], m["silhouette"], m["davies_bouldin"], m["calinski_harabasz"],
          m["stability_ari"], m["k"] == k) for m in metrics],
    )

    summary = []
    for c in range(1, k + 1):
        member = labels == c
        zc = z[member].mean(axis=0)
        scores = group_scores(zc)
        profile = {name: round(float(np.median(raw[member, j])), 3) for j, name in enumerate(names)}
        prices = price_groups.get(c, [])
        summary.append({
            "cluster": c,
            "label": make_label(scores),
            "n_hex": int(member.sum()),
            "profile": profile,
            "z_profile": {**{n: round(float(v), 2) for n, v in zip(names, zc)},
                          **{f"group_{g}": round(v, 2) for g, v in scores.items()}},
            "price_median": float(np.median(prices)) if prices else None,
            "price_n": len(prices),
        })
    for s in summary:
        cur.execute(
            """INSERT INTO class_summary (cluster, label, n_hex, profile, z_profile,
                   price_median, price_n) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (s["cluster"], s["label"], s["n_hex"], json.dumps(s["profile"]),
             json.dumps(s["z_profile"]), s["price_median"], s["price_n"]),
        )
    return summary


def write_reports(root, metrics, k, summary):
    out = os.path.join(root, "data", "classification")
    os.makedirs(out, exist_ok=True)

    with open(os.path.join(out, "k_metrics.csv"), "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(metrics[0]) + ["chosen"])
        writer.writeheader()
        for m in metrics:
            writer.writerow({**m, "chosen": m["k"] == k})

    names = [name for name, _, _ in FEATURES]
    with open(os.path.join(out, "class_profiles.csv"), "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["cluster", "label", "n_hex", "price_median"] + names)
        for s in summary:
            writer.writerow([s["cluster"], s["label"], s["n_hex"], s["price_median"]]
                            + [s["profile"][n] for n in names])

    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print(f"Eredmények: {out} (ábra nélkül: a matplotlib nincs telepítve)")
        return

    ks = [m["k"] for m in metrics]
    fig, axes = plt.subplots(1, 3, figsize=(12, 3.6))
    for ax, key, title in zip(axes, ["inertia", "silhouette", "stability_ari"],
                              ["Könyök (inertia)", "Sziluett", "Stabilitás (ARI)"]):
        ax.plot(ks, [m[key] for m in metrics], marker="o", color="#37474f")
        ax.axvline(k, color="#c62828", linestyle="--", linewidth=1)
        ax.set_title(title)
        ax.set_xlabel("k")
        ax.grid(alpha=0.3)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "k_selection.png"), dpi=150)
    print(f"Eredmények: {out} (k_metrics.csv, class_profiles.csv, k_selection.png)")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("root")
    parser.add_argument("--k", type=int, help="osztályok száma (alapból a mutatók döntenek)")
    args = parser.parse_args()

    conn = connect()
    try:
        with conn.cursor() as cur:
            features = compute_features(cur, args.root)
            save_features(cur, features)

            excluded = [f for f in features if f["excluded_reason"]]
            print(f"Hatszögek: {len(features)}, ebből {len(excluded)} kimarad hiányzó adat miatt")
            reasons = {}
            for f in excluded:
                for name in f["excluded_reason"].removeprefix("hiányzik: ").split(", "):
                    reasons[name] = reasons.get(name, 0) + 1
            for name, count in sorted(reasons.items(), key=lambda item: -item[1]):
                print(f"  {name}: {count}")

            ids, raw, x, z = scale(features)
            if len(ids) < 50:
                raise SystemExit(f"Csak {len(ids)} hatszögnek van minden adata, ez kevés.")

            print("A k megválasztása:")
            metrics = evaluate_k(x)
            if args.k is not None and args.k < 2:
                raise SystemExit("A k legalább 2 legyen.")
            k = args.k or choose_k(metrics)
            print(f"Választott k = {k}" + (" (kézzel megadva)" if args.k else ""))

            labels, distances = final_clustering(x, z, k)
            features_by_id = {f["hex_id"]: f for f in features}
            price_groups = validate_price(features_by_id, ids, labels)
            summary = save_results(cur, ids, labels, distances, raw, z, metrics, k, price_groups)
        conn.commit()
    finally:
        conn.close()

    print("Osztályok:")
    for s in summary:
        price = f"{s['price_median']:.0f}" if s["price_median"] is not None else "–"
        print(f"  {s['cluster']}. {s['label']:<60s} {s['n_hex']:5d} hatszög, "
              f"medián ár {price} ezer Ft/m²")
    write_reports(args.root, metrics, k, summary)


if __name__ == "__main__":
    main()
