import json
import math
import os
import sys

import numpy as np
import tifffile
from PIL import Image
from scipy import ndimage

SOURCES = [
    ("kozuti", "közúti"),
    ("vasuti", "vasúti"),
    ("repulesi", "repülési"),
    ("uzemi", "üzemi"),
]

BAND_COLORS = [
    (0, 254, 0),
    (0, 201, 0),
    (1, 120, 2),
    (255, 255, 1),
    (247, 213, 1),
    (236, 169, 0),
    (209, 43, 1),
    (203, 1, 1),
    (120, 1, 119),
    (1, 0, 202),
    (0, 0, 120),
]
BAND_LABELS = ["35 alatt", "35–40", "40–45", "45–50", "50–55", "55–60", "60–65", "65–70", "70 felett"]
BAND_MIDPOINTS = [32.5, 37.5, 42.5, 47.5, 52.5, 57.5, 62.5, 67.5, 72.5]
N_BANDS = 9
NODATA = 255

OVERLAY_COLORS = [
    (99, 99, 99),
    (199, 199, 254),
    (160, 80, 0),
    (103, 173, 1),
    (254, 200, 199),
    (201, 254, 201),
    (255, 255, 255),
    (0, 0, 0),
    (200, 0, 200),
    (140, 120, 180),
]

MAX_COLOR_DISTANCE = 100
FILL_MAX_PX = 5
DISPLAY_MIN_BAND = 3
FIRST_UNRELIABLE = 9


def read_geotiff(path):
    with tifffile.TiffFile(path) as tif:
        page = tif.pages[0]
        tags = {tag.name: tag.value for tag in page.tags}
        image = page.asarray()

    scale = tags.get("ModelPixelScaleTag")
    tie = tags.get("ModelTiepointTag")
    if scale is None or tie is None:
        raise SystemExit(f"{path}: nincs benne georeferálás (ModelPixelScale/ModelTiepoint).")

    geokeys = list(tags.get("GeoKeyDirectoryTag", []))
    keys = {geokeys[i]: geokeys[i + 3] for i in range(4, len(geokeys), 4)}
    if keys.get(1024) != 2:  # GTModelTypeGeoKey: 2 = földrajzi (fok)
        raise SystemExit(
            f"{path}: nem földrajzi (fokos) koordinátákban van. Mind a négy térképet "
            "ugyanazzal a beállítással georeferáld, mint a kozuti_eov.tif-et (WGS84)."
        )

    if image.ndim != 3 or image.shape[2] < 3:
        raise SystemExit(f"{path}: RGB képet vártam, ez {image.shape} alakú.")

    i, j, _, x, y, _ = tie[:6]
    lon0 = x - i * scale[0]
    lat0 = y + j * scale[1]
    return image[..., :3], (lon0, lat0, scale[0], scale[1])


def color_lut():
    refs = np.array(BAND_COLORS + OVERLAY_COLORS, float)
    q = np.arange(64) * 4 + 2
    r, g, b = np.meshgrid(q, q, q, indexing="ij")
    colors = np.stack([r, g, b], -1).reshape(-1, 3).astype(float)
    dist = np.sqrt(((colors[:, None, :] - refs[None]) ** 2).sum(-1))
    best = dist.argmin(1)
    ok = (best < FIRST_UNRELIABLE) & (dist.min(1) < MAX_COLOR_DISTANCE)
    return np.where(ok, best, NODATA).astype(np.uint8)


def classify(rgb, lut):
    idx = ((rgb[..., 0] >> 2).astype(np.int32) << 12) \
        | ((rgb[..., 1] >> 2).astype(np.int32) << 6) \
        | (rgb[..., 2] >> 2)
    return lut[idx]


def map_region(cls):
    known = cls < N_BANDS
    closed = ndimage.binary_closing(known, structure=np.ones((3, 3)), iterations=8)
    filled = ndimage.binary_fill_holes(closed)
    labels, n = ndimage.label(filled)
    if n == 0:
        raise SystemExit("Egyetlen zajszínt sem találtam: biztosan a stratégiai zajtérkép képe?")
    sizes = ndimage.sum(filled, labels, range(1, n + 1))
    return labels == (int(np.argmax(sizes)) + 1)


def clean(cls, region):
    cls = cls.copy()
    cls[~region] = NODATA
    structure = np.ones((3, 3), bool)

    for band in (2, 8):
        mask = cls == band
        cls[mask & ~ndimage.binary_opening(mask, structure=structure)] = NODATA

    purple = cls == 8
    if purple.any():
        near_red = ndimage.binary_dilation(cls == 7, iterations=3)
        labels, n = ndimage.label(purple, structure=structure)
        touches = ndimage.maximum(near_red, labels, index=np.arange(1, n + 1)).astype(bool)
        keep = np.zeros(n + 1, bool)
        keep[1:] = touches
        cls[purple & ~keep[labels]] = NODATA

    known = cls < N_BANDS
    dist, (ri, ci) = ndimage.distance_transform_edt(~known, return_indices=True)
    out = np.where(dist <= FILL_MAX_PX, cls[ri, ci], NODATA).astype(np.uint8)
    out[~region] = NODATA

    med = ndimage.median_filter(out, size=3)
    out = np.where((out < N_BANDS) & (med < N_BANDS), med, out).astype(np.uint8)

    med7 = ndimage.median_filter(np.where(out == NODATA, 0, out), size=7)
    fix = (out == 2) & (med7 >= 3)
    out[fix] = med7[fix]
    return out


def combine(stack):
    mid = np.array(BAND_MIDPOINTS + [0.0] * (256 - N_BANDS))
    energy = np.zeros(stack.shape[1:], float)
    any_known = np.zeros(stack.shape[1:], bool)
    for layer in stack:
        known = layer < N_BANDS
        energy[known] += 10 ** (mid[layer[known]] / 10)
        any_known |= known
    level = np.full(stack.shape[1:], np.nan)
    level[any_known] = 10 * np.log10(energy[any_known])
    band = np.where(level <= 35, 0, np.ceil((level - 35) / 5))
    band = np.clip(np.nan_to_num(band, nan=NODATA), 0, N_BANDS - 1).astype(np.uint8)
    band[~any_known] = NODATA
    return band


def mercator_y(lat):
    return math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))


def overlay_png(band, grid, path):
    lon0, lat0, _, py = grid
    h, w = band.shape
    lat_top, lat_bottom = lat0, lat0 - h * py
    y_top, y_bottom = mercator_y(lat_top), mercator_y(lat_bottom)
    rows = np.empty(h, int)
    for i in range(h):
        y = y_top + (i + 0.5) / h * (y_bottom - y_top)
        lat = math.degrees(2 * math.atan(math.exp(y)) - math.pi / 2)
        rows[i] = min(h - 1, max(0, int((lat0 - lat) / py)))
    resampled = band[rows]

    palette_index = np.where(
        (resampled >= DISPLAY_MIN_BAND) & (resampled < N_BANDS), resampled, 0
    ).astype(np.uint8)
    img = Image.fromarray(palette_index, mode="P")
    palette = [0, 0, 0]
    for band_index in range(1, 256):
        color = BAND_COLORS[band_index] if band_index < N_BANDS else (0, 0, 0)
        palette.extend(color)
    img.putpalette(palette)
    img.info["transparency"] = 0
    img.save(path, optimize=True, transparency=0)


def preview_png(band, path, scale=4):
    palette = np.array([c for c in BAND_COLORS[:N_BANDS]] + [(255, 255, 255)] * (256 - N_BANDS), np.uint8)
    rgb = palette[band]
    img = Image.fromarray(rgb)
    img.resize((max(1, band.shape[1] // scale), max(1, band.shape[0] // scale)), Image.NEAREST).save(path)


def main():
    if len(sys.argv) < 2:
        raise SystemExit("Usage: noise_maps.py <PROJECT_ROOT>")

    noise_dir = os.path.join(sys.argv[1], "data", "noise")
    web_dir = os.path.join(noise_dir, "web")
    os.makedirs(web_dir, exist_ok=True)

    lut = color_lut()
    grid = None
    names, bands, regions = [], [], []

    for key, label in SOURCES:
        path = os.path.join(noise_dir, f"{key}_eov.tif")
        if not os.path.exists(path):
            print(f"{key}: {path} nincs meg, kihagyom.")
            continue
        rgb, this_grid = read_geotiff(path)
        if grid is None:
            grid, shape = this_grid, rgb.shape[:2]
        elif rgb.shape[:2] != shape or not np.allclose(this_grid, grid, rtol=0, atol=1e-9):
            raise SystemExit(
                f"{path}: más a rácsa, mint az elsőé. Ugyanazzal a .points fájllal és "
                "beállításokkal georeferáld, mint a többit."
            )
        cls = classify(rgb, lut)
        region = map_region(cls)
        band = clean(cls, region)
        names.append((key, label))
        bands.append(band)
        regions.append(region)
        covered = (band[region] < N_BANDS).mean()
        print(f"{key}: térképterület {region.mean():.1%} a képből, ebből {covered:.1%} kapott sávot")

    if not bands:
        raise SystemExit(f"Nem találtam zajtérképet a {noise_dir} mappában (*_eov.tif).")

    combined = combine(np.stack(bands))

    any_region = np.logical_or.reduce(regions)
    ys, xs = np.nonzero(any_region)
    y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
    lon0, lat0, px, py = grid
    crop_grid = (lon0 + x0 * px, lat0 - y0 * py, px, py)

    layers = np.stack([combined] + bands)[:, y0:y1, x0:x1]
    np.save(os.path.join(web_dir, "noise_classes.npy"), layers)

    overlay_png(layers[0], crop_grid, os.path.join(web_dir, "overlay.png"))
    for (key, _), layer in zip([("osszesitett", "")] + names, layers):
        preview_png(layer, os.path.join(web_dir, f"preview_{key}.png"))

    c_lon0, c_lat0, _, _ = crop_grid
    h, w = layers.shape[1:]
    meta = {
        "west": c_lon0,
        "north": c_lat0,
        "east": c_lon0 + w * px,
        "south": c_lat0 - h * py,
        "pixel_lon": px,
        "pixel_lat": py,
        "width": int(w),
        "height": int(h),
        "layers": ["összesített"] + [label for _, label in names],
        "band_labels": BAND_LABELS,
        "band_colors": ["#%02x%02x%02x" % c for c in BAND_COLORS[:N_BANDS]],
        "display_min_band": DISPLAY_MIN_BAND,
        "source": "Budapest és vonzáskörzete stratégiai zajtérképe, 2017 (Vibrocomp), Lden",
    }
    with open(os.path.join(web_dir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    shown = ((layers[0] >= DISPLAY_MIN_BAND) & (layers[0] < N_BANDS)).sum()
    print(f"Kész: {len(bands)} forrás, {w}x{h} képpont, a térképen látszó (45 dB felett) "
          f"képpontok: {shown / (layers[0] < N_BANDS).sum():.1%}. Kimenet: {web_dir}")


if __name__ == "__main__":
    main()
