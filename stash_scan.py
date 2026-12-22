"""Stash icon recognition: one screenshot -> grid cells -> icon matching.

Pierre asked for stash price-checking. The Ctrl+F OCR scan can't do it
(stash icons have no printed names), so this module template-matches the
icons themselves:

1. Icon database: poe.ninja exchange overviews carry an `image` URL per
   item (verified live 2026-12-19: items[].image, 108x108 RGBA webp on
   assets.poe.ninja; 557 priced stackables across the 12 exchange
   categories). Icons are downloaded once into icons/ with a manifest,
   refreshed when older than 7 days. Prices are NOT stored here — they
   come from NinjaClient at scan time, so they're never stale.
2. Grid location: manual calibration in config.json ("stash_grid")
   wins if present. Otherwise auto-detection looks for the periodic
   vertical/horizontal cell-border lines in the left-center of the
   screen (stash panel side). Auto-detect is a heuristic — if it fails
   or matches look wrong, calibrate manually (README explains how) or
   send the saved stash_debug.jpg screenshot for calibration help.
3. Matching: each occupied cell is compared against every icon template
   (downscaled to 32x32, composited on dark background) by normalized
   cross-correlation, at two scales (full cell, center 78% crop) since
   the in-game icon may not fill the cell exactly. Best match above
   threshold wins. Stack numbers are OCR'd from the cell corners
   (best effort, default 1) reusing the winrt OCR from screen_scan.

HONEST LIMITATIONS: calibration-dependent (resolution/UI scale);
distinct-icon stackables (currency, fragments, runes, essences,
omens, bones, catalysts...) plus every poe.ninja unique (weapons,
armours, accessories, flasks, jewels, charms, sanctum relics,
tablets), matched over their full multi-cell footprint. Rare/magic
gear is NOT identified — its icon is just a base type, and unique
matches must clear a higher bar so rare bases sharing art don't
false-positive. Similar-looking icons (e.g. catalyst tiers) can
confuse the matcher; treat totals as an estimate, Ctrl+E anything big.
"""
from __future__ import annotations

import hashlib
import io
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from price_sources import (EXCHANGE_CATEGORIES, UNIQUE_CATEGORIES,
                           USER_AGENT, _http_json)

APP_DIR = Path(__file__).parent
ICONS_DIR = APP_DIR / "icons"
MANIFEST_PATH = ICONS_DIR / "manifest.json"
TEMPLATES_PATH = ICONS_DIR / "templates.npz"
UNIQUE_VECS_PATH = ICONS_DIR / "unique_vecs.npz"
DEBUG_PATH = APP_DIR / "stash_debug.jpg"
OCR_DEBUG_PATH = APP_DIR / "ocr_debug.png"  # stack-count OCR sheet
OCR_DEBUG_DENOISED_PATH = APP_DIR / "ocr_debug_denoised.png"
ICON_TTL_SECONDS = 7 * 86400
TEMPLATE_SIZE = 32
COARSE_SIZE = 16        # two-stage matching: 16x16 gray shortlist first
COARSE_SHORTLIST = 32   # candidates per crop that get full 32x32 NCC
# (32, not 16: the DB now holds ~1100 templates incl. all uniques,
# and a 16-shortlist could crowd out the true icon.)
MATCH_THRESHOLD = 0.75
# Unique gear is matched with gamma-corrected vectors (in-game art
# is much darker than poe.ninja icons: Grip of Winter gloves score
# 0.56 raw / 0.60 gamma on Pierre's screenshot, next unique 0.29 /
# 0.45) and must clear score+margin bars: rare/magic items share
# base art with some uniques, and a false "Mageblood" label is
# worse than no label. Essence/ring cells score <=0.59 gamma vs
# 1x1 uniques but with margin <0.08, so the margin gate rejects.
UNIQUE_MATCH_THRESHOLD = 0.55
UNIQUE_MATCH_MARGIN = 0.12  # over 2nd distinct unique name
# Multi-cell uniques get a higher bar. A rare 2x3 shield
# ("Beast Bastion" Aureate Targe, Pierre 2026-12-19) false-matched
# as the 1x2 unique flask Opportunity (6.9 ex label): a sub-footprint
# crop of the shield's right half scores ~0.51 gamma on his
# downscaled screenshot with a wide margin, clearing 0.55/0.12 live
# at full res. Rare merchant boots likewise scored 0.559/0.132 as
# Nightfall. True multi-cell uniques on his screenshots: Grip of
# Winter 0.604 (margin 0.154), Liminal Coil 0.646 (0.155),
# Dreadfist 0.764, Silverthorne 0.843, Jarngreipr 0.845 — so
# 0.60/0.14 rejects the false positives and keeps every true one.
# 1x1 uniques keep the lower bar (essence/ring cells are already
# margin-rejected there).
UNIQUE_MULTI_MATCH_THRESHOLD = 0.60
UNIQUE_MULTI_MATCH_MARGIN = 0.14
# 1x2 is flasks only (7 templates). Pierre's Ritual Favours
# Blood of the Warrior (2026-12-19) ceilings at 0.595 perfectly
# aligned on his downscaled screenshot — just under the multi
# bar — but with a huge margin over the next flask. Live at
# native 3440x1440 it still missed after the 0.55/0.25 bar
# shipped: the flask cost 1,485 tribute vs his 956, and
# unaffordable Favours items render dimmed/desaturated (his
# crop measures R~=G where the poe.ninja icon is strongly red),
# so the live score sits right at/below 0.55. Fixes: flasks
# also match against 50%-desaturated template variants (score
# 0.594 -> 0.614, margin 0.39 -> 0.47 on his crop), and the
# bar trades more score for margin: 0.50 / 0.28. The shield-
# half false positive that motivated the multi bar was 0.57
# with margin only 0.17, so it stays rejected.
UNIQUE_FLASK_MATCH_THRESHOLD = 0.50
UNIQUE_FLASK_MATCH_MARGIN = 0.28
MANIFEST_VERSION = 6    # v6: force Forgemarks re-fetch (v5 partial)
# Offset-refined matches (searching nearby positions for a better
# alignment) can overfit — cut skill gems matched runes at 0.73-0.78
# this way — so refined matches must clear a higher bar.
REFINED_THRESHOLD = 0.80
# Essences only: offset-refined essence matches clear 0.75 (their
# icons are color-distinct; tab tests showed no false essences).
ESSENCE_REFINED_THRESHOLD = 0.70  # match_cell adds +0.005 margin
# (0.70, not 0.74: Arcanist's Etcher in inventory refined to
# 0.711 on Pierre's screenshot; essence/tablet/currency only.)
STACK_OCR_TIMEOUT = 8.0  # batched count OCR; counts default to 1 past this
# Count-OCR sheet geometry. Windows OCR reads the full 5x5-tile sheet
# (1060x660 at 1440p) but returns 0 words for sparse retry sheets
# (1060x264 / 1060x132) and single 212x132 per-slot tiles — Pierre's
# console, 2026-12-19: tl read 11 words, every smaller sheet read 0.
# So EVERY count sheet is built at least 5 rows tall, repeating its
# content rows to fill (see _build_count_sheet).
COUNT_SHEET_COLS = 5
COUNT_SHEET_MIN_ROWS = 5
COUNT_TILE_PAD = 20
# Dark background icons are composited onto (stash cells are dark).
_BG = (24, 20, 16)


class StashScanUnavailable(Exception):
    """User-facing failure; message shown in the panel as-is."""


def _require_numpy():
    try:
        import numpy
        return numpy
    except ImportError as e:
        raise StashScanUnavailable(
            "numpy is not installed (needed for icon matching).\n"
            "Run:  pip install -r requirements.txt") from e


def _require_pil():
    try:
        from PIL import Image
        return Image
    except ImportError as e:
        raise StashScanUnavailable(
            "Pillow is not installed (needed for the screenshot).\n"
            "Run:  pip install -r requirements.txt") from e


# --------------------------------------------------------------------------
# Icon database (download + cache)
# --------------------------------------------------------------------------

def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def _load_manifest() -> dict | None:
    if MANIFEST_PATH.exists():
        try:
            return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
    return None


def _manifest_fresh(manifest: dict | None, league: str) -> bool:
    if not manifest or manifest.get("league") != league:
        return False
    if manifest.get("version", 1) < MANIFEST_VERSION:
        return False  # new version adds categories; re-fetch list once
    if time.time() - manifest.get("fetched_at", 0) > ICON_TTL_SECONDS:
        return False
    items = manifest.get("items", {})
    if len(items) < 100:  # clearly incomplete download
        return False
    return all((ICONS_DIR / meta["file"]).exists()
               for meta in items.values())


def _icon_footprint(url: str) -> tuple[int, int]:
    """Item footprint (w, h in cells) from a poecdn icon URL.

    The URL path carries base64 JSON like [25,14,{"f":...,"w":2,
    "h":3,...}] — verified live 2026-12-19 on unique weapons/
    armours. Exchange stackables (assets.poe.ninja) have no such
    segment and are 1x1.
    """
    import base64
    for seg in url.split("/"):
        try:
            pad = "=" * (-len(seg) % 4)
            data = json.loads(base64.urlsafe_b64decode(seg + pad))
        except Exception:  # noqa: BLE001 - not the metadata segment
            continue
        if isinstance(data, list):
            for part in data:
                if isinstance(part, dict) and "w" in part and "h" in part:
                    return int(part["w"]), int(part["h"])
    return 1, 1


def ensure_icons(league: str, progress=None) -> dict:
    """Return manifest {items: {key: {file, category, name, w, h}}}.

    Key is the display name for exchange stackables; unique variants
    sharing a name (different bases) key by poe.ninja detailsId, with
    the display name in meta["name"] for price lookup. progress(done,
    total, name) is called during download so the panel can show
    progress (throttled to ~2x/second). ~1100 small icons (598
    stackables/tablets + ~500 uniques), downloaded 16 at a time with
    a 10s per-file cap — a one-time cost per week at most;
    already-downloaded icons are skipped.
    """
    manifest = _load_manifest()
    if _manifest_fresh(manifest, league):
        return manifest
    if progress:
        progress(0, 0, "fetching icon list")

    # Collect key -> meta from exchange overviews (stackables) and
    # stash overviews (ALL uniques + precursor tablets), fetched in
    # parallel (sequential round-trips blocked first run).
    from concurrent.futures import ThreadPoolExecutor, as_completed

    def fetch_overview(kind, cat):
        q = urllib.parse.urlencode({"league": league, "type": cat})
        if kind == "stash":
            url = ("https://poe.ninja/poe2/api/economy/stash/current/"
                   f"item/overview?{q}")
        else:
            url = ("https://poe.ninja/poe2/api/economy/exchange/"
                   f"current/overview?{q}")
        data, _ = _http_json(url, timeout=10)
        return kind, cat, data

    wanted: dict[str, dict] = {}
    seen_icons: set[tuple[str, str]] = set()
    jobs = ([("exchange", c) for c in EXCHANGE_CATEGORIES]
            + [("stash", c) for c in UNIQUE_CATEGORIES])
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(fetch_overview, kind, cat)
                   for kind, cat in jobs]
        for fut in as_completed(futures):
            try:
                kind, cat, data = fut.result(timeout=20)
            except Exception:  # noqa: BLE001 - skip a category, keep rest
                continue
            if kind == "exchange":
                lines = [{"name": i.get("name"), "icon": i.get("image")}
                         for i in data.get("items", [])]
            else:
                lines = data.get("lines", [])
            for line in lines:
                name, image = line.get("name"), line.get("icon")
                if not name or not image:
                    continue
                # Variants (corrupted, same base) share name+icon:
                # one template is enough, price lookup is by name
                # (cheapest variant, see NinjaClient).
                if (name, image) in seen_icons:
                    continue
                seen_icons.add((name, image))
                key = name
                if key in wanted and wanted[key]["url"] != image:
                    key = line.get("detailsId") or \
                        f"{name} ({line.get('baseType', cat)})"
                if key in wanted:
                    continue
                w, h = _icon_footprint(image)
                wanted[key] = {"url": image, "category": cat,
                               "name": name, "w": w, "h": h,
                               "base": line.get("baseType", "")}
    if len(wanted) < 100:
        raise StashScanUnavailable(
            "Could not fetch the icon list from poe.ninja "
            f"(got {len(wanted)} items). Check your connection and retry.")

    ICONS_DIR.mkdir(exist_ok=True)
    items: dict[str, dict] = {}
    total = len(wanted)
    todo = []
    used_files: dict[str, str] = {}
    for key, meta in sorted(wanted.items()):
        fname = _slug(key) + ".webp"
        # Two keys can slug-collide (apostrophes); keep files unique.
        if fname in used_files and used_files[fname] != meta["url"]:
            fname = _slug(key) + "-" + hashlib.sha1(
                meta["url"].encode()).hexdigest()[:6] + ".webp"
        used_files[fname] = meta["url"]
        entry = {**meta, "file": fname}
        if (ICONS_DIR / fname).exists():
            items[key] = entry
        else:
            todo.append((key, entry))

    def fetch(job):
        key, entry = job
        req = urllib.request.Request(entry["url"],
                                     headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=10) as resp:
            (ICONS_DIR / entry["file"]).write_bytes(resp.read())
        return key, entry

    # 16 parallel connections to the CDN; sequential would take minutes.
    done = len(items)
    last_progress = 0.0
    if progress:
        progress(done, total, "")
    with ThreadPoolExecutor(max_workers=16) as pool:
        futures = [pool.submit(fetch, job) for job in todo]
        for fut in as_completed(futures):
            done += 1
            try:
                key, entry = fut.result()
                items[key] = entry
            except Exception:  # noqa: BLE001 - one bad icon shouldn't kill all
                pass
            # Panel feedback at least every ~0.5s while downloading.
            if progress and (done == total
                             or time.time() - last_progress > 0.5):
                last_progress = time.time()
                progress(done, total, "")
    manifest = {"league": league, "fetched_at": time.time(),
                "version": MANIFEST_VERSION, "items": items}
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    return manifest


# --------------------------------------------------------------------------
# Template matching (numpy; pure given images, synthetic-tested)
# --------------------------------------------------------------------------

def _corner_mask():
    """Pixels to ignore: stack count (top-left) + tier numeral (bottom-right).

    Templates have neither, so including those corners only adds noise.
    Tier (I/II/III) is read separately — Orb/Greater/Perfect variants
    share the identical icon file, verified on Pierre's screenshot.
    """
    np = _require_numpy()
    mask = np.ones((TEMPLATE_SIZE, TEMPLATE_SIZE), dtype=bool)
    mask[:11, :13] = False    # stack count
    mask[23:, 21:] = False    # tier numeral
    return np.repeat(mask[:, :, None], 3, axis=2).ravel()


_MASK = None
_MASK_COUNT = 0
_COARSE_MASK = None
_COARSE_MASK_COUNT = 0


def _resample():
    """BICUBIC for full/coarse template+query vectors.

    Bilinear is ~1.6x faster but shifted essence recognition on
    Pierre's screenshots (2026-12-19), so full/coarse stay bicubic;
    only the gem/unique vectorizers use bilinear (verified exact
    recognition there). Cache key carries a vectorizer version so
    old templates.npz rebuilds once when this changes."""
    return _require_pil().BICUBIC


def _masked_unit(vec, mask, count):
    np = _require_numpy()
    vec = np.where(mask, vec, 0.0)
    vec[mask] -= vec[mask].sum() / count
    norm = float(np.sqrt(vec @ vec))
    return vec / norm if norm > 0 else vec


def _to_vector(img_rgb) -> "object":
    """PIL RGB image -> masked mean-centered unit-norm vector (32x32x3)."""
    global _MASK, _MASK_COUNT
    np = _require_numpy()
    if _MASK is None:
        _MASK = _corner_mask()
        _MASK_COUNT = int(_MASK.sum())
    small = img_rgb.resize((TEMPLATE_SIZE, TEMPLATE_SIZE), _resample())
    vec = np.asarray(small, dtype=np.float32).ravel()
    return _masked_unit(vec, _MASK, _MASK_COUNT)


def _to_coarse_vector(img_rgb) -> "object":
    """16x16 grayscale masked unit vector for two-stage shortlisting."""
    global _COARSE_MASK, _COARSE_MASK_COUNT
    np = _require_numpy()
    if _COARSE_MASK is None:
        mask = np.ones((COARSE_SIZE, COARSE_SIZE), dtype=bool)
        mask[:6, :7] = False    # stack count (scaled corner mask)
        mask[12:, 11:] = False  # tier numeral
        _COARSE_MASK = mask.ravel()
        _COARSE_MASK_COUNT = int(_COARSE_MASK.sum())
    small = img_rgb.convert("L").resize((COARSE_SIZE, COARSE_SIZE),
                                        _resample())
    vec = np.asarray(small, dtype=np.float32).ravel()
    return _masked_unit(vec, _COARSE_MASK, _COARSE_MASK_COUNT)



def _masked_unit_batch(vecs, mask, count):
    """_masked_unit for a stack of rows (same math, no per-row loop:
    Ctrl+F vectorizes ~60k crops and the Python loop dominated)."""
    np = _require_numpy()
    mask_f = mask.astype(np.float32)
    vecs = vecs * mask_f
    vecs -= (vecs.sum(axis=1, keepdims=True) / count) * mask_f
    norms = np.sqrt((vecs * vecs).sum(axis=1, keepdims=True))
    return np.divide(vecs, norms, out=vecs, where=norms > 0)


def _coarse_vectors(imgs):
    """Batched _to_coarse_vector: PIL resize per crop, then one
    stacked masked-unit pass instead of per-row Python."""
    global _COARSE_MASK, _COARSE_MASK_COUNT
    np = _require_numpy()
    if not imgs:
        return np.empty((0, COARSE_SIZE * COARSE_SIZE), dtype=np.float32)
    if _COARSE_MASK is None:
        _to_coarse_vector(imgs[0])  # initializes mask globals
    resample = _resample()
    stack = np.stack([np.asarray(
        c.convert("L").resize((COARSE_SIZE, COARSE_SIZE), resample),
        dtype=np.float32).ravel() for c in imgs])
    return _masked_unit_batch(stack, _COARSE_MASK, _COARSE_MASK_COUNT)


_BOX_INTEGRAL: dict = {}  # id(img) -> (img, bbox, integral)


def _coarse_box_vectors(img, rects):
    """Coarse 16x16 masked vectors for many rects of one image via
    a summed-area table: each cell is the box mean of its source
    pixels instead of a PIL resize. Scores land within ~0.02 of
    the exact PIL coarse vectors (masked identically) at ~10x
    less cost — refine offset ranking vectorized thousands of
    crops per scan and PIL resize dominated Ctrl+F.
    The integral over the rects' bbox is cached for reuse across
    the ranking stages of one scan."""
    global _BOX_INTEGRAL, _COARSE_MASK, _COARSE_MASK_COUNT
    np = _require_numpy()
    if not rects:
        return np.empty((0, COARSE_SIZE * COARSE_SIZE), dtype=np.float32)
    if _COARSE_MASK is None:
        _to_coarse_vector(img.crop((0, 0, 8, 8)))
    x0 = max(0, min(r[0] for r in rects))
    y0 = max(0, min(r[1] for r in rects))
    x1 = min(img.width, max(r[0] + r[2] for r in rects))
    y1 = min(img.height, max(r[1] + r[3] for r in rects))
    cache = _BOX_INTEGRAL.get(id(img))
    if cache is not None and cache[0] is img \
            and cache[1][0] <= x0 and cache[1][1] <= y0 \
            and cache[1][2] >= x1 and cache[1][3] >= y1:
        _img, (x0, y0, x1, y1), ii = cache
    else:
        # int32 summed-area (exact; float64 integral over a
        # near-full-frame bbox was a Ctrl+F hotspot, and the
        # single-entry cache recomputed it whenever stash and
        # inventory threads alternated bboxes).
        gray = np.asarray(img.crop((x0, y0, x1, y1)).convert("L"))
        ii = np.zeros((gray.shape[0] + 1, gray.shape[1] + 1),
                      dtype=np.int32)
        ii[1:, 1:] = np.cumsum(np.cumsum(
            gray, axis=0, dtype=np.int32), axis=1, dtype=np.int32)
        if len(_BOX_INTEGRAL) > 2:
            _BOX_INTEGRAL.clear()
        _BOX_INTEGRAL[id(img)] = (img, (x0, y0, x1, y1), ii)
    r = np.asarray(rects, dtype=np.float64)
    n = len(r)
    edges = np.arange(COARSE_SIZE + 1) / COARSE_SIZE
    xs = np.clip(np.round(r[:, 0:1] - x0 + r[:, 2:3] * edges)
                 .astype(int), 0, x1 - x0)
    ys = np.clip(np.round(r[:, 1:2] - y0 + r[:, 3:4] * edges)
                 .astype(int), 0, y1 - y0)
    vals = ii[ys[:, :, None], xs[:, None, :]]
    box = (vals[:, 1:, 1:] - vals[:, :-1, 1:]
           - vals[:, 1:, :-1] + vals[:, :-1, :-1])
    area = ((ys[:, 1:] - ys[:, :-1])[:, :, None]
            * (xs[:, 1:] - xs[:, :-1])[:, None, :])
    vecs = (box / np.maximum(area, 1)).reshape(n, -1).astype(np.float32)
    return _masked_unit_batch(vecs, _COARSE_MASK, _COARSE_MASK_COUNT)


def _full_vectors(imgs):
    global _MASK, _MASK_COUNT
    np = _require_numpy()
    if not imgs:
        return np.empty((0, TEMPLATE_SIZE * TEMPLATE_SIZE * 3),
                        dtype=np.float32)
    if _MASK is None:
        _to_vector(imgs[0])  # initializes mask globals
    resample = _resample()
    stack = np.stack([np.asarray(
        c.resize((TEMPLATE_SIZE, TEMPLATE_SIZE), resample),
        dtype=np.float32).ravel() for c in imgs])
    return _masked_unit_batch(stack, _MASK, _MASK_COUNT)


def _full_and_coarse_vectors(imgs):
    """(full, coarse) vectors from ONE 32x32 resize per crop.

    Coarse shortlist vectors are the 2x2 block mean of the full
    resize (gray) instead of a second PIL convert+resize: the
    shortlist only needs the true icon inside the top
    COARSE_SHORTLIST, and block-mean vs bicubic-16 ranking was
    recognition-identical on Pierre's screenshots/tests. Saves
    ~6k resizes per Ctrl+F. Exact _coarse_vectors stays for
    refine offset ranking, where ranking precision matters."""
    global _MASK, _MASK_COUNT, _COARSE_MASK, _COARSE_MASK_COUNT
    np = _require_numpy()
    if _MASK is None:
        _to_vector(imgs[0])
    if _COARSE_MASK is None:
        _to_coarse_vector(imgs[0])
    resample = _resample()
    stack = np.empty((len(imgs), TEMPLATE_SIZE, TEMPLATE_SIZE, 3),
                     dtype=np.float32)
    for i, c in enumerate(imgs):
        stack[i] = np.asarray(
            c.resize((TEMPLATE_SIZE, TEMPLATE_SIZE), resample),
            dtype=np.float32)
    full = _masked_unit_batch(stack.reshape(len(imgs), -1),
                              _MASK, _MASK_COUNT)
    gray = stack @ np.array([0.299, 0.587, 0.114], dtype=np.float32)
    n = len(imgs)
    coarse_stack = gray.reshape(n, COARSE_SIZE, 2,
                                COARSE_SIZE, 2).mean(axis=(2, 4))
    coarse = _masked_unit_batch(
        coarse_stack.reshape(n, -1), _COARSE_MASK, _COARSE_MASK_COUNT)
    return full, coarse


def build_templates(manifest: dict):
    """Load all icons -> (names, matrix, coarse, metas) unit vectors.

    names are DISPLAY names (unique variants share one); metas[i]
    is the manifest entry for template i (category, footprint w/h).
    Resizing ~1100 icons takes ~1-2s, so callers should prefer
    load_templates_with_meta(), which caches in icons/templates.npz.
    """
    np = _require_numpy()
    Image = _require_pil()
    names, rows, coarse_rows, metas = [], [], [], []
    for key, meta in sorted(manifest["items"].items()):
        try:
            icon = Image.open(ICONS_DIR / meta["file"]).convert("RGBA")
        except Exception:  # noqa: BLE001 - skip unreadable icon files
            continue
        bg = Image.new("RGBA", icon.size, _BG + (255,))
        composited = Image.alpha_composite(bg, icon).convert("RGB")
        names.append(meta.get("name", key))
        metas.append(meta)
        rows.append(_to_vector(composited))
        coarse_rows.append(_to_coarse_vector(composited))
    if not names:
        raise StashScanUnavailable("Icon database is empty — delete the "
                                   "icons/ folder and scan again to re-download.")
    return names, np.vstack(rows), np.vstack(coarse_rows), metas


def _manifest_key(manifest: dict) -> str:
    """Cache key: changes whenever the icon set or league changes."""
    h = hashlib.sha256()
    h.update(b"vectorizer-v3-bicubic-full-coarse")
    h.update(str(manifest.get("league", "")).encode())
    for name, meta in sorted(manifest.get("items", {}).items()):
        h.update(name.encode())
        h.update(str(meta.get("file", "")).encode())
        h.update(str(meta.get("url", "")).encode())
    return h.hexdigest()


def load_templates_with_meta(manifest: dict):
    """(names, matrix, coarse, metas) from icons/templates.npz if it
    matches the manifest, else build + cache them."""
    np = _require_numpy()
    key = _manifest_key(manifest)
    if TEMPLATES_PATH.exists():
        try:
            with np.load(TEMPLATES_PATH) as data:
                if str(data["key"]) == key and "metas" in data:
                    return (list(data["names"]), data["matrix"],
                            data["coarse"],
                            json.loads(str(data["metas"])))
        except Exception:  # noqa: BLE001 - corrupt cache -> rebuild
            pass
    names, matrix, coarse, metas = build_templates(manifest)
    try:
        ICONS_DIR.mkdir(exist_ok=True)
        tmp = TEMPLATES_PATH.with_suffix(".tmp.npz")
        np.savez(tmp, key=key, names=np.array(names),
                 matrix=matrix, coarse=coarse,
                 metas=json.dumps(metas))
        tmp.replace(TEMPLATES_PATH)
    except OSError:
        pass  # cache is an optimization, never a failure
    return names, matrix, coarse, metas


def load_templates(manifest: dict) -> tuple[list[str], "object", "object"]:
    names, matrix, coarse, _metas = load_templates_with_meta(manifest)
    return names, matrix, coarse


_CELL_STATS_CACHE: dict = {}


def _cell_stats(cell_rgb):
    """(std, bright_frac, p95) of the cell interior, cached per cell
    object: occupancy, ghost rejection and count-ghost checks each
    used to redo the same 32x32 resize + percentile on the same
    crop several times per scan. The cache holds a reference to the
    cell so its id can't be reused while cached; bounded size."""
    key = id(cell_rgb)
    hit = _CELL_STATS_CACHE.get(key)
    if hit is not None and hit[0] is cell_rgb:
        return hit[1]
    np = _require_numpy()
    arr = np.asarray(cell_rgb.resize((32, 32)), dtype=np.float32)
    # Ignore the outermost ring (cell border lines).
    inner = arr.mean(axis=2)[3:-3, 3:-3]
    stats = (float(inner.std()), float((inner > 90).mean()),
             float(np.percentile(inner, 95)))
    if len(_CELL_STATS_CACHE) > 1024:
        _CELL_STATS_CACHE.clear()
    _CELL_STATS_CACHE[key] = (cell_rgb, stats)
    return stats


def _cell_occupied(cell_rgb) -> bool:
    """Empty stash cells are dark and uniform; icons are neither.

    Special tabs (Augment soul cores, Essence, ...) draw dim ghost
    placeholder art in empty slots. Ghosts template-match their real
    item at high score (NCC is brightness-invariant) and their std
    (~11-16) clears the old occupancy bar, so Pierre got labels and
    counts for runes/essences he doesn't own (2026-12-19). Measured
    separation is huge: ghost cells p95 gray <= 55, zero pixels
    > 90, max <= 65; the dimmest real matched items across
    currency/essence/augment/gem/ritual/delirium tabs have
    p95 >= 108 and >= 7% bright pixels. A cell with essentially no
    bright pixels is a ghost/empty slot, whatever its std says.
    """
    if cell_rgb.size[0] < 8 or cell_rgb.size[1] < 8:
        return False
    std, bright, _p95 = _cell_stats(cell_rgb)
    # std floor 8 (not 14): dark multi-cell gear cells (Dreadfist
    # top-left std 13.2) must reach the unique pass; ghost
    # placeholders that slip in are rejected by _ghost_dim at
    # match/count level. Truly empty cells measure std < 7.
    return std > 8.0 or bright > 0.04


def _ghost_dim(cell_rgb, name: str | None = None) -> bool:
    """True for ghost placeholder art / empty special-tab slots.

    See _cell_occupied notes for measured separation. Applied at
    match/count level, not occupancy: dark multi-cell gear has
    individual cells this dim (Dreadfist's top-left cell bright
    0.001, p95 48 on Pierre's merchant screenshot) and the unique
    pass still needs those cells as candidate origins — its union
    crop is ghost-checked instead.
    """
    if cell_rgb.size[0] < 8 or cell_rgb.size[1] < 8:
        return True
    _std, bright, p95 = _cell_stats(cell_rgb)
    # Thresholds sit between matched ghosts (bright 0.000,
    # p95 <= 55) and the dimmest real items. Sparse line-art omens
    # are far dimmer in game than their poe.ninja icons: Pierre's
    # Ritual Omen of Amelioration (2026-12-19) matched at 0.762
    # but measured bright 0.009 / p95 68 and the old bar
    # (bright < 0.02 and p95 < 75) rejected it as a ghost — it was
    # worth 0.14 div, the real best pick. Ghost placeholders have
    # essentially NO bright pixels, so require near-zero bright
    # AND ghost-range p95; sparse real icons clear at least one.
    if name and "Essence of " in name:
        # Essence ghost 2026-12-20 (2.9 ex pill left of 8.1 ex,
        # bottom-right Essence tab): placeholder art measured
        # bright 0.007 / p95 34 — just over the generic
        # bright < 0.005 bar, so it priced an unowned slot.
        # Real essences are far brighter (dimmest matched
        # bright >= 0.07, p95 >= 108; the x1 slot beside the
        # ghost measured 0.072 / 107), so essences get a
        # stricter bar like omens. Sweep/inference pass a
        # synthetic essence name for their candidate cells.
        return bright < 0.03 and p95 < 90
    if cell_rgb.size[0] < 64 and bright < 0.02 and p95 < 60:
        # 1080p Ritual ghost (Pierre 2026-12-21, 7.1 chaos pill
        # on an empty slot): at 52px cells an offset crop pulls
        # slot-border/ornament pixels in, bright leaks to
        # 0.006-0.01 past the 0.005 bar, while p95 stays deep
        # ghost-range (~38; ghosts <=55). The dimmest real
        # sparse omen measures p95 68, so p95 < 60 with only
        # border-leak bright is a ghost at small cell sizes.
        # 1440p cells (>=64px) keep the calibrated bars below.
        return True
    if name and name.startswith("Omen of "):
        # Expedition ghost 2026-12-20: placeholder arc measured
        # bright 0.000 / p95 53 in the screenshot, but an offset
        # crop can pull p95 past 60 (slot border/neighbour art).
        # Real sparse omens still have SOME bright pixels
        # (Amelioration bright 0.009), so for omens near-zero
        # bright alone is the ghost tell.
        return bright < 0.005 and p95 < 90
    return bright < 0.005 and p95 < 60


_TIER_PREFIXES = ("Lesser ", "Greater ", "Perfect ")


def _tier_strokes(cell_rgb) -> int:
    """Count tier-numeral strokes (II/III) in the cell's bottom-right.

    Orb/Greater/Perfect variants share one icon; the game prints the
    tier as a roman numeral. Calibrated on Pierre's screenshot:
    base ~5 bright px / 0 strokes, II ~60px / 2, III ~87px / 3.
    Returns 0 (base), 2 (Greater) or 3 (Perfect).
    """
    np = _require_numpy()
    w, h = cell_rgb.size
    if w < 8 or h < 8:
        return 0
    a = np.asarray(cell_rgb).astype(np.int16)
    corner = a[int(h * 0.70):, int(w * 0.62):]
    bright = corner.mean(axis=2) > 150
    if int(bright.sum()) < 35:
        return 0
    col = bright.sum(axis=0)
    groups, in_group = 0, False
    for v in col:
        if v >= 8 and not in_group:
            groups += 1
            in_group = True
        elif v < 8:
            in_group = False
    return groups if groups in (2, 3) else 0


def _resolve_tier(candidates: list[str], cell_rgb) -> str:
    """Pick among tied tier variants (same icon) via the tier numeral."""
    if len(candidates) == 1:
        return candidates[0]
    bases = {c.removeprefix("Greater ").removeprefix("Perfect ")
             .removeprefix("Lesser ") for c in candidates}
    if len(bases) != 1:
        return candidates[0]  # tie across different items: take first
    strokes = _tier_strokes(cell_rgb)
    want = {3: "Perfect ", 2: "Greater ", 0: ""}[strokes]
    for c in candidates:
        if want and c.startswith(want):
            return c
        if not want and not c.startswith(_TIER_PREFIXES):
            return c
    return candidates[0]


def _cell_crops(cell_rgb) -> list:
    """Full cell + center crop (icon may sit inside cell padding).

    Degenerate/tiny cells return [] instead of raising in PIL crop
    (regression: 'lower' less than 'upper' crashed the scan thread).
    """
    w, h = cell_rgb.size
    if w < 8 or h < 8:
        return []
    crops = [cell_rgb]
    # Bottom-masked variant: some icons render larger in game than
    # their poe.ninja template (Gemcutter's Prism diamond fills the
    # 1080p inventory cell; clean score 0.65 < 0.75 bar, Pierre
    # 2026-12-21). Masking the bottom strip with cell bg scored
    # 0.81 — the price pill covering the bottom in his screenshot
    # did the same, which is why offline pill shots matched but
    # live clean captures missed. Margin to 2nd was huge (0.42).
    try:
        Image = _require_pil()
        masked = cell_rgb.copy()
        masked.paste(Image.new("RGB", (w, h - int(h * 0.80)), _BG),
                     (0, int(h * 0.80)))
        crops.append(masked)
    except Exception:  # noqa: BLE001 - extra crop is best-effort
        pass
    # Multiple center crops: icon inset varies by window type
    # (stash vs reward vs vendor grids scale icons differently;
    # tablets only matched at one inset before this).
    for frac in (0.05, 0.11, 0.18):
        mx, my = int(w * frac), int(h * frac)
        if w - 2 * mx >= 8 and h - 2 * my >= 8:
            crops.append(cell_rgb.crop((mx, my, w - mx, h - my)))
    return crops


def match_cell(cell_rgb, names: list[str], matrix, coarse=None,
               threshold: float = MATCH_THRESHOLD,
               allowed=None) -> tuple[str, float] | None:
    """Best icon match for one cell image, or None below threshold.

    With `coarse` templates, a 16x16 grayscale pass shortlists the top
    COARSE_SHORTLIST icons per crop and full 32x32 NCC runs only on
    those. `allowed` restricts to a subset of template indices (e.g.
    1x1 items for single cells, one footprint for multi-cell uniques)
    so multi-cell unique art can't crowd out / false-match stackables.
    """
    np = _require_numpy()
    if matrix is None or len(names) == 0:
        return None
    allowed = (np.arange(len(names)) if allowed is None
               else np.asarray(list(allowed), dtype=int))
    if len(allowed) == 0:
        return None
    best_names, best_score = [], threshold
    for crop in _cell_crops(cell_rgb):
        if coarse is not None and len(allowed) > COARSE_SHORTLIST:
            coarse_scores = coarse[allowed] @ _to_coarse_vector(crop)
            short = np.argpartition(-coarse_scores,
                                    COARSE_SHORTLIST)[:COARSE_SHORTLIST]
            idx = allowed[short]
        else:
            idx = allowed
        scores = matrix[idx] @ _to_vector(crop)
        top = float(scores.max())
        if top > best_score + 0.005:
            best_score = top
            best_names = [names[idx[i]] for i in
                          np.where(scores >= top - 0.005)[0]]
    if not best_names:
        return None
    return _resolve_tier(best_names, cell_rgb), best_score


def match_cells(cells, names: list[str], matrix, coarse=None,
                threshold: float = MATCH_THRESHOLD, allowed=None) -> list:
    """match_cell for many cells; coarse + full passes batched."""
    np = _require_numpy()
    allowed = (np.arange(len(names)) if allowed is None
               else np.asarray(list(allowed), dtype=int))
    if coarse is None or len(allowed) <= COARSE_SHORTLIST:
        return [match_cell(c, names, matrix, None, threshold, allowed)
                for c in cells]
    # Flatten (cell, crop) pairs, batch the coarse scoring.
    pairs = [(i, crop) for i, cell in enumerate(cells)
             for crop in _cell_crops(cell)]
    if not pairs:
        return [None] * len(cells)
    full_vecs, coarse_vecs = _full_and_coarse_vectors(
        [crop for _i, crop in pairs])
    coarse_scores = coarse_vecs @ np.ascontiguousarray(
        coarse[allowed].T)
    shortlists = allowed[np.argpartition(-coarse_scores, COARSE_SHORTLIST,
                                         axis=1)[:, :COARSE_SHORTLIST]]
    # Full 32x32 scoring for every pair in chunked einsum instead of
    # one small matvec per pair (same scores, far less overhead).
    pair_scores = np.empty(shortlists.shape, dtype=np.float32)
    for s in range(0, len(pairs), 64):
        chunk = shortlists[s:s + 64]
        pair_scores[s:s + 64] = np.einsum(
            "pkd,pd->pk", matrix[chunk], full_vecs[s:s + 64])
    best_names: list[list[str]] = [[] for _ in cells]
    best_score = [threshold] * len(cells)
    for (i, _crop), idx, scores in zip(pairs, shortlists, pair_scores):
        top = float(scores.max())
        if top > best_score[i] + 0.005:
            best_score[i] = top
            best_names[i] = [names[idx[k]] for k in
                             np.where(scores >= top - 0.005)[0]]
    return [(_resolve_tier(best_names[i], cells[i]), best_score[i])
            if best_names[i] else None for i in range(len(cells))]


_UNIQUE_VEC_CACHE: dict[str, "object"] = {}
_UNIQUE_MATRIX_CACHE: dict = {}
_UNIQUE_VECS_LOADED = False


def _load_unique_vecs_disk(template_meta):
    """Fill _UNIQUE_VEC_CACHE from icons/unique_vecs.npz when it
    matches the current icon set (same manifest key as templates).
    Building the vectors from icon files cost ~1.7s of prewarm;
    the npz loads in ~50ms. Best-effort: any mismatch/corruption
    just falls back to building (and re-saving) them."""
    global _UNIQUE_VECS_LOADED
    if _UNIQUE_VECS_LOADED:
        return
    _UNIQUE_VECS_LOADED = True
    np = _require_numpy()
    files = sorted({m["file"] for m in template_meta or []
                    if str(m.get("category", "")).startswith("Unique")})
    key = hashlib.sha256(
        ("unique-vec-v4-desat-redbg|" + "|".join(files))
        .encode()).hexdigest()
    if UNIQUE_VECS_PATH.exists():
        try:
            with np.load(UNIQUE_VECS_PATH) as data:
                if str(data["key"]) == key:
                    for fname, vec in zip(data["files"], data["vecs"]):
                        _UNIQUE_VEC_CACHE[str(fname)] = vec
                    return
        except Exception:  # noqa: BLE001 - corrupt cache -> rebuild
            pass
    _UNIQUE_VEC_CACHE["_disk_key"] = key  # type: ignore[assignment]


def _save_unique_vecs_disk():
    """Persist built unique vectors (called after prewarm builds
    every footprint, so the cache is complete)."""
    key = _UNIQUE_VEC_CACHE.pop("_disk_key", None)
    if not key:
        return
    np = _require_numpy()
    files = sorted(f for f in _UNIQUE_VEC_CACHE
                    if not f.startswith("_"))
    if not files:
        return
    try:
        ICONS_DIR.mkdir(exist_ok=True)
        tmp = UNIQUE_VECS_PATH.with_suffix(".tmp.npz")
        np.savez(tmp, key=key, files=np.array(files),
                 vecs=np.vstack([_UNIQUE_VEC_CACHE[f] for f in files]))
        tmp.replace(UNIQUE_VECS_PATH)
    except Exception:  # noqa: BLE001 - cache is an optimization
        pass


def _normalize_red_bg(a):
    """Dark-red slot background -> navy, in-place on a float array.

    Some reward items sit on a dark-red background instead of navy
    (Pierre's Favours Empire's Grasp gloves, 2026-12-19: bg
    ~RGB 42,3,3, dimmed grey art). Templates composite onto navy,
    so the red field alone dragged the match to 0.39 (margin 0.31);
    repainting dark-red pixels navy scored 0.62+ at the true rect.
    Thresholds keep grey/brown art (channel spread < 18) and bright
    red art (r >= 95, e.g. flask liquid) untouched. Works on
    HxWx3 and NxHxWx3 arrays; templates pass through the same
    normalization, so dark-red art pixels shift consistently.
    """
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    mask = ((r >= 25) & (r < 95) & (g < 40) & (b < 40)
            & (r > g + 18) & (r > b + 18))
    a[mask] = (8.0, 10.0, 38.0)
    return a


def _unique_vector(img_rgb):
    """Gamma-corrected 48x48 unit vector (no corner mask).

    In-game unique art renders far darker than the poe.ninja icon;
    sqrt gamma lifts shadows and roughly doubles the margin over
    the next unique (Grip of Winter 0.60 vs 0.45 on Pierre's
    screenshot). No corner mask: multi-cell art fills the corners.
    """
    np = _require_numpy()
    a = _normalize_red_bg(np.asarray(
        img_rgb.resize((48, 48), _require_pil().BILINEAR),
        dtype=np.float32))
    v = np.sqrt(a).ravel()  # sqrt(255) factor cancels in unit norm
    v = v - v.mean()
    norm = float(np.sqrt(v @ v))
    return v / norm if norm > 0 else v


def _unique_vectors(imgs):
    np = _require_numpy()
    if not imgs:
        return np.empty((0, 48 * 48 * 3), dtype=np.float32)
    bilinear = _require_pil().BILINEAR
    stack = _normalize_red_bg(np.stack(
        [np.asarray(c.resize((48, 48), bilinear), dtype=np.float32)
         for c in imgs]))
    vecs = np.sqrt(stack).reshape(len(imgs), -1)
    vecs -= vecs.mean(axis=1, keepdims=True)
    norms = np.sqrt((vecs * vecs).sum(axis=1, keepdims=True))
    return np.divide(vecs, norms, out=vecs, where=norms > 0)


def _unique_matrix(names, template_meta, footprint):
    """(cand_names, cand_matrix) for one footprint, cached:
    rebuilding/vstacking ~140 gamma vectors per candidate rect
    made reward scans slow. First build loads icon files — the
    overlay prewarms this in the background (prewarm_uniques)."""
    np = _require_numpy()
    Image = _require_pil()
    _load_unique_vecs_disk(template_meta)
    cache_key = (footprint, len(template_meta or []),
                 template_meta[0].get("file") if template_meta else "")
    cached = _UNIQUE_MATRIX_CACHE.get(cache_key)
    if cached is None:
        cand = []
        for i, meta in enumerate(template_meta or []):
            if (meta.get("w", 1), meta.get("h", 1)) != footprint:
                continue
            if not str(meta.get("category", "")).startswith("Unique"):
                continue
            fname = meta["file"]
            vec = _UNIQUE_VEC_CACHE.get(fname)
            comp = None
            if vec is None:
                try:
                    icon = Image.open(ICONS_DIR / fname).convert("RGBA")
                except Exception:  # noqa: BLE001 - skip unreadable icon
                    continue
                bg = Image.new("RGBA", icon.size, (8, 10, 38, 255))
                comp = Image.alpha_composite(bg, icon).convert("RGB")
                vec = _unique_vector(comp)
                _UNIQUE_VEC_CACHE[fname] = vec
            cand.append((names[i], vec))
            if True:
                # Unaffordable reward items render dimmed/
                # desaturated in game (Ritual Favours flask,
                # Pierre 2026-12-19; top-left Atziri's Disdain
                # missed live at 0 tribute the same evening —
                # grey art vs gold icon): a 50%-color template
                # variant matches that rendering far better.
                # Same name, so best/second-distinct logic in
                # _unique_best_from_scores treats the pair as
                # one candidate. All unique footprints.
                dkey = fname + "#desat50"
                dvec = _UNIQUE_VEC_CACHE.get(dkey)
                if dvec is None:
                    if comp is None:
                        try:
                            icon = Image.open(
                                ICONS_DIR / fname).convert("RGBA")
                        except Exception:  # noqa: BLE001
                            continue
                        bg = Image.new("RGBA", icon.size,
                                       (8, 10, 38, 255))
                        comp = Image.alpha_composite(
                            bg, icon).convert("RGB")
                    from PIL import ImageEnhance
                    dvec = _unique_vector(
                        ImageEnhance.Color(comp).enhance(0.5))
                    _UNIQUE_VEC_CACHE[dkey] = dvec
                cand.append((names[i], dvec))
        mat = np.vstack([v for _n, v in cand]) if cand else None
        cached = ([n for n, _v in cand], mat,
                  np.ascontiguousarray(mat.T) if mat is not None
                  else None)
        _UNIQUE_MATRIX_CACHE[cache_key] = cached
    return cached


def prewarm_uniques(names, template_meta):
    """Build every footprint's unique matrix + gem templates ahead
    of the first scan (icon file loads happen here, not mid-scan)."""
    footprints = {(m.get("w", 1), m.get("h", 1))
                  for m in template_meta or []
                  if str(m.get("category", "")).startswith("Unique")}
    for fp in footprints:
        _unique_matrix(names, template_meta, fp)
    _save_unique_vecs_disk()
    _gem_templates()


def _unique_best_from_scores(scores, cand_names):
    np = _require_numpy()
    order = np.argsort(-scores)
    best_name, best = cand_names[order[0]], float(scores[order[0]])
    second = 0.0
    for j in order[1:]:
        if cand_names[j] != best_name:
            second = float(scores[j])
            break
    return best_name, best, second


def _unique_best(crop, names, template_meta, footprint):
    """(best_name, best_score, second_distinct_score) or None."""
    cand_names, cand_matrix, cand_t = _unique_matrix(
        names, template_meta, footprint)
    if cand_matrix is None:
        return None
    return _unique_best_from_scores(
        _unique_vector(crop) @ cand_t, cand_names)


def _unique_best_batch(crops, names, template_meta, footprint):
    """_unique_best for many crops: one batched matmul, and the
    best/second-distinct extraction vectorized (per-row argsort
    over ~140 candidates x ~15k trial crops was seconds)."""
    np = _require_numpy()
    cand_names, cand_matrix, cand_t = _unique_matrix(
        names, template_meta, footprint)
    if cand_matrix is None or not crops:
        return [None] * len(crops)
    scores = _unique_vectors(crops) @ cand_t
    best_idx = np.argmax(scores, axis=1)
    best = scores[np.arange(len(crops)), best_idx]
    # Second distinct name: mask out every template sharing the
    # best name (flask desat variants), then max again.
    # Second distinct name from the top-3 only (desat variants
    # come in pairs, so a distinct name is always in the top 3);
    # the full same-name mask was crops x candidates bool.
    name_arr = np.array(cand_names)
    k = min(3, scores.shape[1])
    top_idx = np.argpartition(-scores, k - 1, axis=1)[:, :k]
    top_scores = np.take_along_axis(scores, top_idx, axis=1)
    order = np.argsort(-top_scores, axis=1)
    top_idx = np.take_along_axis(top_idx, order, axis=1)
    top_scores = np.take_along_axis(top_scores, order, axis=1)
    distinct = name_arr[top_idx] != name_arr[best_idx][:, None]
    second = np.where(distinct, top_scores, -np.inf).max(axis=1)
    second = np.where(np.isfinite(second), second, 0.0)
    return [(cand_names[j], float(b), float(s))
            for j, b, s in zip(best_idx, best, second)]


_UNIQUE24_CACHE: dict = {}


def _unique_best_batch24(crops, names, template_meta, footprint):
    """_unique_best_batch at 24x24 (1728 dims vs 6912): alignment
    search scores thousands of trial crops and the 48x48 matmul
    dominated Ctrl+F. 24x24 scores run ~0.03-0.09 HIGHER (smoother
    art), so this is for search/gating only — winners are
    re-scored exact 48x48 before the acceptance bar."""
    np = _require_numpy()
    cand_names, cand_matrix, _ct = _unique_matrix(
        names, template_meta, footprint)
    if cand_matrix is None or not crops:
        return [None] * len(crops)
    key = (footprint, len(cand_names), cand_names[0])
    mat_t = _UNIQUE24_CACHE.get(key)
    if mat_t is None:
        m = cand_matrix.reshape(len(cand_names), 48, 48, 3)
        m = m.reshape(len(cand_names), 24, 2, 24, 2, 3) \
            .mean(axis=(2, 4)).reshape(len(cand_names), -1)
        m = m - m.mean(axis=1, keepdims=True)
        norms = np.sqrt((m * m).sum(axis=1, keepdims=True))
        m = np.divide(m, norms, out=m, where=norms > 0)
        mat_t = np.ascontiguousarray(m.T)
        _UNIQUE24_CACHE[key] = mat_t
    bilinear = _require_pil().BILINEAR
    stack = _normalize_red_bg(np.stack(
        [np.asarray(c.resize((24, 24), bilinear), dtype=np.float32)
         for c in crops]))
    vecs = np.sqrt(stack).reshape(len(crops), -1)
    vecs -= vecs.mean(axis=1, keepdims=True)
    norms = np.sqrt((vecs * vecs).sum(axis=1, keepdims=True))
    vecs = np.divide(vecs, norms, out=vecs, where=norms > 0)
    scores = vecs @ mat_t
    best_idx = np.argmax(scores, axis=1)
    best = scores[np.arange(len(crops)), best_idx]
    # Second distinct name from the top-3 only (desat variants
    # come in pairs, so a distinct name is always in the top 3);
    # the full same-name mask was crops x candidates bool.
    name_arr = np.array(cand_names)
    k = min(3, scores.shape[1])
    top_idx = np.argpartition(-scores, k - 1, axis=1)[:, :k]
    top_scores = np.take_along_axis(scores, top_idx, axis=1)
    order = np.argsort(-top_scores, axis=1)
    top_idx = np.take_along_axis(top_idx, order, axis=1)
    top_scores = np.take_along_axis(top_scores, order, axis=1)
    distinct = name_arr[top_idx] != name_arr[best_idx][:, None]
    second = np.where(distinct, top_scores, -np.inf).max(axis=1)
    second = np.where(np.isfinite(second), second, 0.0)
    return [(cand_names[j], float(b), float(s2))
            for j, b, s2 in zip(best_idx, best, second)]


def _unique_trial_search(img, raw, ks, initials, gate, fp,
                         pitch_x, pitch_y, names, template_meta,
                         max_live=None):
    """Hierarchical alignment search for unique candidates.

    Full grid was 49 trial crops per candidate (flasks 315) and
    Ctrl+F runs it per geometry — ~15k crops on Pierre's Favours
    screenshot. Score vs offset is a smooth peak (1px cliff only
    at the very top, handled by the flask fine stage), so: cross
    search along both axes, 3x3 step-neighbourhood around the
    cross winner, inset variants at the winner only. Same
    acceptance bar afterwards; verified recognition-identical on
    Pierre's Favours/merchant screenshots + synthetic tests.
    Returns {k: (best_u, rect, crop)} for candidates >= gate."""
    step_x = max(3, int(pitch_x * 0.09))
    step_y = max(3, int(pitch_y * 0.09))
    if fp == (1, 2):
        axis_y = [n * step_y for n in range(-7, 8)]
        axis_x = [n * step_x for n in range(-3, 4)]
        insets = (-0.04, 0.05)
    else:
        # +-5 steps: refined origins sit ~20px off true item
        # origin at 1080p (Bones of Ullr 288,243 vs 306,265;
        # step 4, +-2 missed the 0.86 peak entirely).
        axis_y = [n * step_y for n in range(-5, 6)]
        axis_x = [n * step_x for n in range(-5, 6)]
        insets = (0.05,)
    best_by_k = {}
    live = []
    for k, best_u in zip(ks, initials):
        if best_u is not None and best_u[1] >= gate:
            best_by_k[k] = (best_u, raw[k][2], raw[k][3])
            live.append(k)
    # Overlapping live twins (snapped/unsnapped, same item)
    # each ran the full trial grid — keep best-initial twin.
    _live_sorted = sorted(live, key=lambda k: -best_by_k[k][0][1])
    live = []
    for k in _live_sorted:
        if any(_rect_overlap(raw[k][2], raw[j][2]) > 0.5
               for j in live):
            continue
        live.append(k)
    if max_live and len(live) > max_live:
        # Reward speed: 137 live candidates across footprints
        # on Favours, most false; true uniques' initials rank
        # top-16 per footprint (verified on Pierre's screenshot,
        # same 10 items). Cap trial search, keep initials.
        live = sorted(live, key=lambda k: -best_by_k[k][0][1])[:max_live]

    def run_trials(trials):
        """trials: [(k, rect)] -> fold winners into best_by_k,
        return {k: best (dx, dy)} offset seen this round."""
        if not trials:
            return {}
        crops = [img.crop((r[0], r[1], r[0] + r[2], r[1] + r[3]))
                 for _k, r in trials]
        bests = _unique_best_batch24(crops, names, template_meta, fp)
        round_best = {}
        for (k, rect), crop, trial_best in zip(trials, crops, bests):
            if trial_best is None:
                continue
            if k not in round_best or \
                    trial_best[1] > round_best[k][0]:
                round_best[k] = (trial_best[1], rect)
            if trial_best[1] > best_by_k[k][0][1]:
                best_by_k[k] = (trial_best, rect, crop)
        return round_best

    # Stage 1: cross along both axes through the detected origin.
    # Multi-cell: 2D coarse grid instead — refined origins sit
    # diagonally ~20px off (Bones of Ullr +18/+22 at 1080p) and
    # neither axis alone scores, so the cross never finds it.
    trials = []
    for k in live:
        if best_by_k[k][0][1] >= 0.90:
            continue  # settled; exact rescore still applies
        x, y, uw, uh = raw[k][2]
        if fp == (1, 2):
            for dy in axis_y:
                if dy:
                    trials.append((k, (x, y + dy, uw, uh)))
            for dx in axis_x:
                if dx:
                    trials.append((k, (x + dx, y, uw, uh)))
        else:
            for dy in axis_y[::2]:
                for dx in axis_x[::2]:
                    if dx or dy:
                        trials.append((k, (x + dx, y + dy, uw, uh)))
    round_best = run_trials(trials)
    # Stage 2: 3x3 step neighbourhood around each cross winner
    # (origin included as a centre when the cross found nothing
    # better — diagonals around the detected rect still matter).
    trials = []
    for k in live:
        if best_by_k[k][0][1] >= 0.90:
            continue
        x, y, uw, uh = raw[k][2]
        cx, cy = x, y
        if k in round_best and \
                round_best[k][0] > best_by_k[k][0][1] - 1e-9:
            cx, cy = round_best[k][1][0], round_best[k][1][1]
        for dy in (-step_y, 0, step_y):
            for dx in (-step_x, 0, step_x):
                if (cx + dx, cy + dy) == (x, y):
                    continue  # initial crop already scored
                trials.append((k, (cx + dx, cy + dy, uw, uh)))
    run_trials(trials)
    # Stage 3: inset variants at the winning rect only.
    trials = []
    for k in live:
        if best_by_k[k][0][1] >= 0.90:
            continue
        x, y, uw, uh = best_by_k[k][1]
        for inset in insets:
            ix, iy = int(uw * inset), int(uh * inset)
            trials.append((k, (x + ix, y + iy,
                               uw - 2 * ix, uh - 2 * iy)))
    run_trials(trials)
    return best_by_k


def _unique_bar(footprint, cell_px=None):
    """(score, margin) acceptance bar for a unique footprint.

    Small cells (1080p, ~54px vs 72px at 1440p) score uniques
    systematically lower (Ritual Favours near-misses 0.589-0.611
    vs the 0.60 bar, Pierre 2026-12-21): relax score/margin a
    little when the cell is under 64px. Margin still guards
    rare-base lookalikes."""
    if footprint == (1, 1):
        thr, mar = UNIQUE_MATCH_THRESHOLD, UNIQUE_MATCH_MARGIN
    elif footprint == (1, 2):  # flasks only — see constants above
        thr, mar = (UNIQUE_FLASK_MATCH_THRESHOLD,
                    UNIQUE_FLASK_MATCH_MARGIN)
    else:
        thr, mar = UNIQUE_MULTI_MATCH_THRESHOLD, UNIQUE_MULTI_MATCH_MARGIN
    if cell_px is not None and cell_px < 64:
        thr -= 0.03
        mar = max(0.08, mar - 0.02)
    return thr, mar


def match_unique(crop, names, template_meta, footprint):
    """Best unique of exactly `footprint`, or None.

    Accepts only score+margin over the second distinct name above
    the footprint's bar (multi-cell footprints use the higher
    UNIQUE_MULTI_* bar) — the guard against rare bases sharing
    art / lookalike uniques.
    """
    best = _unique_best(crop, names, template_meta, footprint)
    if best is None:
        return None
    name, score, second = best
    threshold, margin = _unique_bar(footprint)
    if score >= threshold and score - second >= margin:
        return name, score
    return None


# --------------------------------------------------------------------------
# Uncut gems (dedicated matcher)
#
# poe.ninja prices uncut gems per level (Skill 1-20, Spirit 4-20,
# Support 1-5, verified live 2026-12-19) but the icon is IDENTICAL for
# every level of a type — the level is only the roman numeral printed
# over the icon's bottom. That numeral also wrecked generic matching
# (0/47 on Pierre's skill-gem tab): the corner mask only excludes the
# bottom-right, while "XVIII" spans most of the bottom. So gems get a
# dedicated pass over unmatched slots:
#   type  — NCC vs the 3 type icons, bottom 35% masked out, left half
#           weighted x2 (Skill = rock on the left, Spirit = smooth
#           orb with rock on the right), offset search +-14% of cell
#           (detected slots sit a few px off; with alignment, scores
#           on Pierre's tab were 0.73-0.94 vs 0.65 for a cut gem).
#   level — glyph segmentation of the numeral: wide glyphs (X/V) vs
#           narrow tall glyphs (I), X-vs-V by bottom-row spread.
# Cut gems must stay unrecognized: threshold 0.70 + margin over the
# second type. If the level can't be read, the gem is listed unpriced
# rather than priced at a guessed level.
# --------------------------------------------------------------------------

# Unique precursor tablets (poe.ninja UniqueTablets, 2026-12-19).
_UNIQUE_TABLETS = {
    "The Grand Project", "Visions of Paradise",
    "Unforeseen Consequences", "Freedom of Faith", "Clear Skies",
    "Wraeclast Besieged", "Cruel Hegemony", "Season of the Hunt",
    "Mastered Domain",
}
GEM_THRESHOLD = 0.70
GEM_MARGIN = 0.06
_GEM_TYPES = ("Skill", "Spirit", "Support")
_GEM_ICON_FILES = {"Skill": "uncut-skill-gem-level-1.webp",
                   "Spirit": "uncut-spirit-gem-level-4.webp",
                   "Support": "uncut-support-gem-level-1.webp"}
_GEM_TEMPLATES = None
_ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V", 6: "VI", 7: "VII",
          8: "VIII", 9: "IX", 10: "X", 11: "XI", 12: "XII", 13: "XIII",
          14: "XIV", 15: "XV", 16: "XVI", 17: "XVII", 18: "XVIII",
          19: "XIX", 20: "XX"}
_ROMAN_LEVEL = {v: k for k, v in _ROMAN.items()}


_GEM_WEIGHTS = None  # (ww, mask, ww_masked_sum) precomputed once


def _gem_weights():
    global _GEM_WEIGHTS
    if _GEM_WEIGHTS is None:
        np = _require_numpy()
        size = TEMPLATE_SIZE
        w = np.ones((size, size), dtype=np.float32)
        w[int(size * 0.65):, :] = 0          # roman numeral band
        w[:size // 4, :size // 3] = 0        # stack count corner
        w[:, :size // 2] *= 2.0              # Skill rock vs Spirit smooth
        ww = np.repeat(w[:, :, None], 3, axis=2).ravel()
        mask = ww > 0
        _GEM_WEIGHTS = (ww, mask, float(ww[mask].sum()))
    return _GEM_WEIGHTS


def _gem_vector(img_rgb):
    """32x32 vector: numeral band masked, left half weighted x2."""
    np = _require_numpy()
    size = TEMPLATE_SIZE
    a = np.asarray(img_rgb.resize((size, size), _require_pil().BILINEAR),
                   dtype=np.float32).ravel()
    ww, mask, ww_sum = _gem_weights()
    vec = a * ww
    # Weighted-mean centering, same math as the original np.average
    # version but with precomputed weights (this ran 34k times on
    # Pierre's gem tab; rebuilding w/mask/ww per call dominated).
    vec[mask] -= (float(vec[mask].sum()) / ww_sum) * ww[mask]
    norm = float(np.sqrt(vec @ vec))
    return vec / norm if norm > 0 else vec


def _gem_vectors(imgs):
    np = _require_numpy()
    if not imgs:
        return np.empty((0, TEMPLATE_SIZE * TEMPLATE_SIZE * 3),
                        dtype=np.float32)
    bilinear = _require_pil().BILINEAR
    size = TEMPLATE_SIZE
    stack = np.stack([np.asarray(c.resize((size, size), bilinear),
                                  dtype=np.float32).ravel()
                      for c in imgs])
    ww, mask, ww_sum = _gem_weights()
    vecs = stack * ww
    vecs -= (vecs.sum(axis=1, keepdims=True) / ww_sum) * ww
    norms = np.sqrt((vecs * vecs).sum(axis=1, keepdims=True))
    return np.divide(vecs, norms, out=vecs, where=norms > 0)


def _gem_templates() -> dict:
    global _GEM_TEMPLATES
    if _GEM_TEMPLATES is None:
        Image = _require_pil()
        out = {}
        for gem_type, fname in _GEM_ICON_FILES.items():
            try:
                icon = Image.open(ICONS_DIR / fname).convert("RGBA")
            except Exception:  # noqa: BLE001 - icon DB incomplete
                continue
            bg = Image.new("RGBA", icon.size, (8, 10, 38, 255))
            composited = Image.alpha_composite(bg, icon).convert("RGB")
            out[gem_type] = _gem_vector(composited)
        _GEM_TEMPLATES = out
    return _GEM_TEMPLATES


def _numeral_glyphs(cell_rgb) -> list[tuple[int, int, object]]:
    """Bright glyph column-groups in the numeral band.

    Returns [(x0, x1, bright_mask_band)] left to right, noise groups
    (icon highlights: short and thin) filtered out. Glyphs are tall
    (most of the band height); noise blobs are not.
    """
    np = _require_numpy()
    w, h = cell_rgb.size
    a = np.asarray(cell_rgb).astype(np.int16)
    band = a[int(h * 0.62):int(h * 0.98)]
    if band.size == 0:
        return []
    bright = ((band.min(axis=2) > 150)
              & ((band.max(axis=2) - band.min(axis=2)) < 60))
    col = bright.sum(axis=0)
    groups = []
    i = 0
    while i < len(col):
        if col[i] >= 2:
            j = i
            while j < len(col) and col[j] >= 1:
                j += 1
            # Keep tall narrow glyphs (I: max col ~full band) and wide
            # glyphs (X/V: width 4+, max col lower — strokes are
            # diagonal). Drop thin short groups: icon highlights.
            if int(col[i:j].max()) >= 3 and not (
                    j - i <= 2 and int(col[i:j].max()) <= 3):
                groups.append((i, j - 1, bright))
            i = j
        else:
            i += 1
    return groups


def _wide_glyph_is_x(bright, x0: int, x1: int) -> bool:
    """X vs V: X has bright pixels at both bottom corners, V only in
    the bottom centre. Bottom-third column spread decides."""
    np = _require_numpy()
    glyph = bright[:, x0:x1 + 1]
    rows = np.where(glyph.any(axis=1))[0]
    if len(rows) == 0:
        return True
    glyph = glyph[rows.min():rows.max() + 1]
    # Bottom quarter only: V converges to a centre point there, X
    # still has both corners. (Bottom third included V's converging
    # strokes and misread V as X on Pierre's tab.)
    bottom = glyph[int(glyph.shape[0] * 0.75):]
    cols = np.where(bottom.any(axis=0))[0]
    if len(cols) == 0:
        return True
    spread = (cols.max() - cols.min() + 1) / max(1, x1 - x0 + 1)
    return spread >= 0.6


def _gem_level_once(cell_rgb) -> int | None:
    """Read the roman-numeral level printed on an uncut gem icon."""
    w, _h = cell_rgb.size
    # Numeral is right-aligned; groups at the far left are icon
    # highlights, never part of it (even level XVIII starts ~25% in).
    glyphs = [g for g in _numeral_glyphs(cell_rgb) if g[1] >= 0.18 * w]
    if not glyphs or len(glyphs) > 5:
        return None
    chars = []
    for x0, x1, bright in glyphs:
        if x1 - x0 + 1 >= max(3, 0.09 * w):  # wide glyph: X or V
            chars.append("X" if _wide_glyph_is_x(bright, x0, x1) else "V")
        else:                            # narrow tall glyph: I
            chars.append("I")
    return _ROMAN_LEVEL.get("".join(chars))


def gem_level(cell_rgb) -> int | None:
    """Scale-invariant level read: vote over canonical cell widths.

    The glyph segmentation thresholds are absolute pixels tuned on
    Pierre's shared (half-res) screenshots, cell ~37px. Live at
    3440x1440 the cell is ~70px: the icon-highlight group left of
    the numeral grows past the 0.18*w filter and the V of XVIII
    sometimes splits in two, giving 6-7 glyph groups -> unread
    (32/45 unread live, 2026-12-19, vs 41/44 read offline).
    Resizing the cell to canonical widths before segmenting makes
    the tuned thresholds apply at any resolution; three widths
    (40/37/44) vote, >=2 must agree. Verified: 41/42 priced at
    native, 2x and 3440x1440 on his earlier gem tab.
    """
    from collections import Counter
    Image = _require_pil()
    w, h = cell_rgb.size
    votes = []
    for target_w in (40, 37, 44):
        if w == target_w:
            cell = cell_rgb
        else:
            cell = cell_rgb.resize(
                (target_w, max(8, round(h * target_w / w))),
                Image.LANCZOS)
        level = _gem_level_once(cell)
        if level is not None:
            votes.append(level)
    if not votes:
        return None
    level, count = Counter(votes).most_common(1)[0]
    return level if count >= 2 else None


def match_uncut_gem(img, rect) -> tuple[str, float, tuple] | None:
    """Match one slot as an uncut gem. Returns (name, score, rect).

    Offset-searches around the detected rect for best alignment; the
    returned rect is the aligned one (labels sit on the real slot).
    All offset/crop vectors are scored in one batched matmul.
    """
    templates = _gem_templates()
    if not templates:
        return None
    np = _require_numpy()
    x, y, w, h = rect
    radius = max(2, int(round(w * 0.14)))
    step = max(1, int(round(w * 0.05)))
    types = list(templates)
    tmpl_matrix = np.vstack([templates[t] for t in types])
    # Offset search on the full cell only, then center-inset crops
    # at the 3 best offsets: 4 insets x ~36 offsets per slot was
    # ~17k gem vectors per Ctrl+F. Inset only refines an already
    # aligned cell, so it can't rescue a wrong offset.
    # Hierarchical offsets: cross search, then 3x3 step
    # neighbourhood around the cross winner (full grid was ~36
    # offsets x 109 slots per Ctrl+F).
    axis = list(range(-radius, radius + 1, step))
    offsets = [(0, dy) for dy in axis] + [(dx, 0) for dx in axis
                                          if dx]
    cells, rects = [], []
    for dx, dy in offsets:
        cell = img.crop((x + dx, y + dy, x + dx + w, y + dy + h))
        cells.append(cell)
        rects.append(((x + dx, y + dy, w, h), cell))
    scores = _gem_vectors(cells) @ tmpl_matrix.T  # (crops, types)
    bx, by = offsets[int(np.argmax(scores.max(axis=1)))]
    extra = [(bx + dx, by + dy) for dy in (-step, 0, step)
             for dx in (-step, 0, step)
             if (bx + dx, by + dy) not in offsets]
    if extra:
        ecells = [img.crop((x + dx, y + dy, x + dx + w, y + dy + h))
                  for dx, dy in extra]
        scores = np.vstack([scores,
                            _gem_vectors(ecells) @ tmpl_matrix.T])
        cells += ecells
        rects += [((x + dx, y + dy, w, h), c)
                  for (dx, dy), c in zip(extra, ecells)]
    top_offsets = np.argsort(-scores.max(axis=1))[:3]
    extra_cells, extra_rects = [], []
    for k in top_offsets:
        rect0, cell = rects[int(k)]
        for crop in _cell_crops(cell)[1:]:
            extra_cells.append(crop)
            extra_rects.append((rect0, cell))
    if extra_cells:
        scores = np.vstack([scores,
                            _gem_vectors(extra_cells) @ tmpl_matrix.T])
        rects = rects + extra_rects
    best = {}
    for ti, gem_type in enumerate(types):
        k = int(np.argmax(scores[:, ti]))
        best[gem_type] = (float(scores[k, ti]), rects[k][0], rects[k][1])
    ranked = sorted(best.items(), key=lambda kv: -kv[1][0])
    gem_type, (score, aligned, cell) = ranked[0]
    second = ranked[1][1][0] if len(ranked) > 1 else 0.0
    if score < GEM_THRESHOLD or score - second < GEM_MARGIN:
        return None
    level = gem_level(cell)
    if level is None and score < 0.75:
        # Marginal + unread = probably not a gem: Pierre's Ritual
        # unique flask top cell false-matched Uncut Support at
        # 0.706 (level unread, hence unpriced anyway) and blocked
        # the flask candidate in the unique pass. Real uncut gems
        # carry a readable numeral or match far above this.
        return None
    if level is None:
        name = f"Uncut {gem_type} Gem (level unread)"
    else:
        name = f"Uncut {gem_type} Gem (Level {level})"
    return name, score, aligned


# Skill gem tab geometry (measured on Pierre's 3440x1440 screenshot,
# 2026-12-19): cells ~63px, pitch ~64x66.5px at 1440p — much tighter
# than stash tabs (70x68 @ 80x90). Splitting the merged navy row with
# the stash pitch yields 10 slots for 12 gem columns and the drift
# skips columns 3 and 8 entirely (no label there, numeral visible).
GEM_CELL = 63.0
GEM_PITCH_X = 64.0
GEM_PITCH_Y = 66.5


def _parse_level_label_boxes(boxes, factor: float, y0: float,
                             scale: float) -> list[tuple[float, int]]:
    """OCR boxes on the label strip -> [(label_center_y, level)].

    A label is a LEVEL token plus a 1-20 number on the same line
    ("LEVEL 19", "LEVEL19", OCR variants "LEVE1 19", "LEVEL I9").
    Requiring the LEVEL token keeps price labels, roman numerals and
    stack counts in the strip from being read as row levels.
    Coordinates are mapped back to full-image y.
    """
    lines: list[list[tuple]] = []
    for box in sorted(boxes, key=lambda b: (b[2] + b[4] / 2, b[1])):
        cy = box[2] + box[4] / 2
        for line in lines:
            ref = line[0]
            if abs(cy - (ref[2] + ref[4] / 2)) <= max(8.0, 0.6 * ref[4]):
                line.append(box)
                break
        else:
            lines.append([box])
    labels: list[tuple[float, int]] = []
    for line in lines:
        tokens = [str(b[0]).upper() for b in
                  sorted(line, key=lambda b: b[1])]
        level = None
        for ti, token in enumerate(tokens):
            if not token.startswith("LEV"):
                continue
            # Fused "LEVEL19" vs OCR-substituted "LEVE1" (1 = L):
            # trailing digits are the level only if the remaining
            # core is a full LEVEL, or no separate number follows.
            m = re.match(r"(LEV[A-Z0-9]*?)(\d{1,2})$", token)
            digits = None
            if m:
                core = m.group(1).translate(
                    str.maketrans("10", "LO"))
                if len(core) >= 5 or ti + 1 >= len(tokens) \
                        or len(m.group(2)) == 2:
                    digits = m.group(2)
            if digits is None:
                # Number is the next token(s): "LEVEL 19", "LEVEL 1 9",
                # with I/l/O OCR substitutions inside the number.
                tail = "".join(tokens[ti + 1:ti + 3])
                tail = tail.translate(str.maketrans("ILO", "110"))
                nm = re.match(r"(\d{1,2})\b", tail)
                digits = nm.group(1) if nm else None
            if digits is not None and 1 <= int(digits) <= 20:
                level = int(digits)
                break
        if level is None:
            continue
        cy = sum(b[2] + b[4] / 2 for b in line) / len(line)
        y = y0 + cy / factor
        # Dedupe double-reads of the same label line.
        if labels and abs(y - labels[-1][0]) < 30 * scale:
            continue
        labels.append((y, level))
    return sorted(labels)


_GEM_LABEL_CACHE: dict = {}


def gem_row_label_levels(img, ocr_boxes_fn=None) -> list[tuple[float, int]]:
    """OCR the "LEVEL NN" row labels on the Skill gem tab.

    Primary row-level source: sparse rows (Pierre's Level 14 row,
    4 gems, glyphs unread) have no row consensus to infer from, but
    the printed label above the row always says the level. One OCR
    call on the narrow left strip of the stash panel, plain crop
    upscaled (Windows OCR returns 0 words on clean binarized sheets;
    plain screenshots read fine). Cached per screenshot strip so the
    reward scan's multiple geometries don't re-OCR. Never raises:
    any failure -> [] and glyph/consensus inference takes over.
    """
    width, height = img.size
    scale = height / _REF_H
    x1 = max(40, int(width * 0.06))
    y0, y1 = int(height * 0.08), int(height * 0.75)
    strip = img.crop((0, y0, x1, y1))
    cache_key = None
    if ocr_boxes_fn is None:
        thumb = strip.resize((32, 64)).tobytes()
        cache_key = (width, height, hashlib.md5(thumb).hexdigest())
        if cache_key in _GEM_LABEL_CACHE:
            return _GEM_LABEL_CACHE[cache_key]
    labels: list[tuple[float, int]] = []
    try:
        if ocr_boxes_fn is None:
            from screen_scan import ocr_image_boxes
            ocr_boxes_fn = ocr_image_boxes
        Image = _require_pil()
        factor = max(2, round(560 / max(1, strip.width)))
        big = strip.resize((strip.width * factor,
                            strip.height * factor), Image.LANCZOS)
        boxes = ocr_boxes_fn(big)
        labels = _parse_level_label_boxes(boxes, factor, y0, scale)
        print(f"[stash] gem LEVEL labels OCR: "
              f"{[(round(y), lv) for y, lv in labels]}")
    except Exception as e:  # noqa: BLE001 - fallback is consensus
        print(f"[stash] gem LEVEL label OCR failed: {e!r}")
        labels = []
    if cache_key is not None:
        _GEM_LABEL_CACHE.clear()
        _GEM_LABEL_CACHE[cache_key] = labels
    return labels


def _gem_row_clusters(occupied, hits, img_width: int,
                      pitch_y: float) -> list[list[int]]:
    """Indices of stash-panel uncut gems grouped by grid row."""
    rows: list[list[int]] = []
    for i, hit in enumerate(hits):
        rect = occupied[i][1]
        if hit is None or rect is None \
                or not hit[0].startswith("Uncut ") \
                or rect[0] >= img_width * 0.3:
            continue
        cy = rect[1] + rect[3] / 2
        for row in rows:
            r0 = occupied[row[0]][1]
            if abs(cy - (r0[1] + r0[3] / 2)) <= 0.4 * pitch_y:
                row.append(i)
                break
        else:
            rows.append([i])
    return rows


def _apply_gem_row_levels(occupied, hits, labels, img_width: int,
                          scale: float) -> None:
    """Assign gem levels row by row, in place on hits.

    Primary: the OCR'd LEVEL label above the row (covers sparse
    rows with no readable glyphs). Fallback: glyph row consensus.
    A strong consensus (>=3 reads, >=75%) that disagrees with the
    label wins — that means OCR misread the label digit, or the
    label above belongs to a section whose own label was missed.
    Label assignment is distance-capped (~2 sub-rows below the
    label); deeper sub-rows have enough gems for consensus.
    """
    from collections import Counter
    pitch_y = GEM_PITCH_Y * scale
    for row in _gem_row_clusters(occupied, hits, img_width, pitch_y):
        levels = []
        for i in row:
            m = re.search(r"\(Level (\d+)\)", hits[i][0])
            if m:
                levels.append(int(m.group(1)))
        consensus = None
        if levels:
            level, count = Counter(levels).most_common(1)[0]
            if (count >= 3 and count >= 0.75 * len(levels)) or \
                    (count >= 2 and count == len(levels)):
                consensus = (level, count)
        row_cy = sum(occupied[i][1][1] + occupied[i][1][3] / 2
                     for i in row) / len(row)
        label_level = None
        for label_y, lv in labels:
            if label_y < row_cy <= label_y + 3.2 * pitch_y:
                label_level = lv  # nearest label above wins
        # Glyph consensus overrides the printed label only when
        # it is broad (>=4): at 1080p XVIII reads XIII on every
        # gem of a sparse 3-gem row (Pierre 2026-12-21 third
        # row), and 3 agreeing misreads must not beat LEVEL 18.
        if label_level is not None and not (
                consensus and consensus[0] != label_level
                and consensus[1] >= 4):
            chosen, source = label_level, "LEVEL label"
        elif consensus:
            chosen, source = consensus[0], "row consensus"
        else:
            continue
        for i in row:
            name = hits[i][0]
            if f"(Level {chosen})" in name:
                continue
            # Consensus alone only fills unread gems, except a lone
            # discordant misread under very strong agreement; a
            # LEVEL label fixes misreads in its row outright.
            if "(level unread)" not in name and source != "LEVEL label" \
                    and not (consensus and consensus[1] >= 4
                             and consensus[1] >= 0.8 * len(levels)):
                continue
            new_name = re.sub(r"\(Level \d+\)|\(level unread\)",
                              f"(Level {chosen})", name)
            if new_name != name:
                print(f"[stash] gem row inference ({source}): "
                      f"{name} -> {new_name} at {occupied[i][1]}")
                hits[i] = (new_name, hits[i][1])


def _gem_grid_sweep(img, occupied, hits, labels):
    """Re-scan gem rows at true gem-tab pitch; return (occupied, hits).

    Slot detection splits merged navy rows with the stash pitch
    (80px), but gem columns pitch at 64px, so columns 3 and 8 never
    get a slot (Pierre, 2026-12-19). When the Skill gem tab is
    showing (>=2 LEVEL labels, or a row of >=4 gems), sweep every
    detected gem row across all 12 columns at gem pitch — column
    phase and row offset refined by gem-template match score — and replace the
    drifted gem hits with the sweep's. Candidates aligning onto the
    same physical gem are deduped by aligned center.
    """
    scale = img.size[1] / _REF_H
    cell = GEM_CELL * scale
    pitch_x, pitch_y = GEM_PITCH_X * scale, GEM_PITCH_Y * scale
    gem_idx = [i for i, h in enumerate(hits)
               if h is not None and h[0].startswith("Uncut ")
               and occupied[i][1] is not None
               and occupied[i][1][0] < img.width * 0.3]
    if len(gem_idx) < 3:
        return occupied, hits
    rows = _gem_row_clusters(occupied, hits, img.width, pitch_y)
    if len(labels) < 2 and not any(len(r) >= 4 for r in rows):
        return occupied, hits
    templates = _gem_templates()
    if not templates:
        return occupied, hits
    np = _require_numpy()
    template_matrix = np.vstack(list(templates.values()))
    _align_cache: dict = {}

    def row_score(centers_x, cy):
        """Sum of clipped best gem-template NCC over a candidate row
        (no offset search — this IS the alignment search).
        Navy-content scoring peaks off-cell (navy is the background
        between icons), so alignment must maximize icon match
        itself. Batched + cached: the phase/offset search revisits
        many of the same cell centers."""
        todo = [(cx, cy) for cx in centers_x
                if (round(cx, 1), round(cy, 1)) not in _align_cache]
        if todo:
            crops = []
            for cx, cyy in todo:
                rect = (int(cx - cell / 2), int(cyy - cell / 2),
                        int(cell), int(cell))
                crops.append(img.crop((rect[0], rect[1],
                                       rect[0] + rect[2],
                                       rect[1] + rect[3])))
            scores = (_gem_vectors(crops) @ template_matrix.T).max(axis=1)
            for (cx, cyy), s in zip(todo, scores):
                _align_cache[(round(cx, 1), round(cyy, 1))] = float(s)
        # Clip per cell: occupied cells reward alignment, empty
        # cells (low score everywhere) don't dominate the sum.
        return sum(max(0.0, min(_align_cache[(round(cx, 1),
                                               round(cy, 1))],
                                0.95) - 0.5)
                   for cx in centers_x)

    row_cys = [sum(occupied[i][1][1] + occupied[i][1][3] / 2
                   for i in row) / len(row) for row in rows]
    # Rows derived from LEVEL labels too: a sparse row whose gems
    # all missed initial detection (Level 14/19 offline) still gets
    # swept. First row center sits ~0.74 pitch below the label
    # center (measured); sub-rows step by pitch until next label.
    for li, (label_y, _lv) in enumerate(labels):
        limit = labels[li + 1][0] - 0.3 * pitch_y \
            if li + 1 < len(labels) else label_y + 2.6 * pitch_y
        cy = label_y + 0.74 * pitch_y
        while cy < limit:
            if not any(abs(cy - existing) <= 0.4 * pitch_y
                       for existing in row_cys):
                row_cys.append(cy)
            cy += pitch_y
    # Gap-fill: a sparse sub-row whose gems all missed initial
    # detection (Level 18 third row, 3 gems, Pierre 2026-12-21)
    # has no cluster, and label OCR can miss too. Insert pitch
    # steps between known rows across any >1.4-pitch gap; empty
    # inserted rows (section labels) simply match nothing.
    row_cys.sort()
    filled = []
    for a, b in zip(row_cys, row_cys[1:]):
        filled.append(a)
        cy = a + pitch_y
        while cy < b - 0.4 * pitch_y:
            filled.append(cy)
            cy += pitch_y
    if row_cys:
        filled.append(row_cys[-1])
    row_cys = filled
    # Panel width scales with HEIGHT, not width: 0.255w is the
    # gem grid's right edge only on 3440x1440 ultrawide. At
    # 1920x1080 it capped centers at 489px and the last two
    # columns (centers ~535/583) never swept (Pierre
    # 2026-12-21 Skill gem tab). Height-based bound covers
    # 12 columns at any aspect; cap at half width so the
    # inventory panel can never enter.
    max_cx = min(img.width * 0.52, img.size[1] * 0.565)
    # Joint phase/row-offset search on the fullest row, coarse then
    # fine; other rows then refine their own offset at fixed phase.
    anchor_cy = sum(occupied[i][1][1] + occupied[i][1][3] / 2
                    for i in max(rows, key=len)) / max(
                        len(r) for r in rows)
    anchor = min(range(len(row_cys)),
                 key=lambda r: abs(row_cys[r] - anchor_cy))
    best = None  # (score, phase, dy)
    for phase_step, dy_step, phase_lo, phase_hi, dy_lo, dy_hi in (
            (4 * scale, 4 * scale, cell / 2, cell / 2 + pitch_x,
             -0.45 * pitch_y, 0.45 * pitch_y),
            (1.0, 1.0, None, None, None, None)):
        if phase_lo is None:
            _s, bp, bd = best
            phase_lo, phase_hi = bp - 4 * scale, bp + 4 * scale
            dy_lo, dy_hi = bd - 4 * scale, bd + 4 * scale
        phase = phase_lo
        while phase <= phase_hi:
            centers = []
            cx = phase
            while cx < max_cx:
                centers.append(cx)
                cx += pitch_x
            dy = dy_lo
            while dy <= dy_hi:
                score = row_score(centers, row_cys[anchor] + dy)
                if best is None or score > best[0]:
                    best = (score, phase, dy)
                dy += dy_step
            phase += phase_step
    _score, best_phase, anchor_dy = best
    centers_x = []
    cx = best_phase
    while cx < max_cx:
        centers_x.append(cx)
        cx += pitch_x
    row_dys = []
    for r, cy0 in enumerate(row_cys):
        if r == anchor:
            row_dys.append(anchor_dy)
            continue
        best_dy, best_row_score = 0.0, -1.0
        dy = -0.45 * pitch_y
        while dy <= 0.45 * pitch_y:
            score = row_score(centers_x, cy0 + dy)
            if score > best_row_score:
                best_dy, best_row_score = dy, score
            dy += max(1.0, 2 * scale)
        row_dys.append(best_dy)
    # Non-gem hits keep their cells; sweep candidates on top of one
    # are skipped so a real item is never double-labeled as a gem.
    other_centers = [(occupied[i][1][0] + occupied[i][1][2] / 2,
                      occupied[i][1][1] + occupied[i][1][3] / 2)
                     for i, h in enumerate(hits)
                     if h is not None and i not in gem_idx
                     and occupied[i][1] is not None]
    collected = []  # (cell_img, rect, hit)
    for cy0, dy in zip(row_cys, row_dys):
        cy = cy0 + dy
        for cx in centers_x:
            if any(abs(cx - ox) < 0.4 * pitch_x
                   and abs(cy - oy) < 0.4 * pitch_y
                   for ox, oy in other_centers):
                continue
            rect = (int(cx - cell / 2), int(cy - cell / 2),
                    int(cell), int(cell))
            gem = match_uncut_gem(img, rect)
            if gem is None:
                continue
            name, score, aligned = gem
            acx = aligned[0] + aligned[2] / 2
            acy = aligned[1] + aligned[3] / 2
            dup = next((c for c in collected
                        if abs(acx - (c[1][0] + c[1][2] / 2))
                        < 0.5 * pitch_x
                        and abs(acy - (c[1][1] + c[1][3] / 2))
                        < 0.5 * pitch_y), None)
            if dup is not None:
                if score <= dup[2][1]:
                    continue
                collected.remove(dup)
            cell_img = img.crop((aligned[0], aligned[1],
                                 aligned[0] + aligned[2],
                                 aligned[1] + aligned[3]))
            collected.append((cell_img, aligned, (name, score)))
    if not collected:
        return occupied, hits
    print(f"[stash] gem grid sweep: {len(collected)} gems at gem "
          f"pitch (was {len(gem_idx)} drifted slots)")
    if len(collected) >= max(3, 0.8 * len(gem_idx)):
        collected_centers = [(r[0] + r[2] / 2, r[1] + r[3] / 2)
                             for _c, r, _h in collected]
        keep = []
        for i in range(len(hits)):
            if i in gem_idx:
                continue
            rect = occupied[i][1]
            # Unmatched drifted slots on top of a sweep gem are
            # duplicate detections of the same physical gem; keeping
            # them inflates occupied/unmatched counts (71/18 vs
            # 44/4 on Pierre's tab).
            if hits[i] is None and rect is not None and any(
                    abs(rect[0] + rect[2] / 2 - cx) < 0.5 * pitch_x
                    and abs(rect[1] + rect[3] / 2 - cy) < 0.5 * pitch_y
                    for cx, cy in collected_centers):
                continue
            keep.append(i)
        occupied = [occupied[i] for i in keep]
        hits = [hits[i] for i in keep]
        for cell_img, rect, hit in collected:
            occupied.append((cell_img, rect))
            hits.append(hit)
    else:
        # Sweep underperformed (not really the gem tab?): only add
        # gems in columns the drifted slots missed entirely.
        gem_centers = [(occupied[i][1][0] + occupied[i][1][2] / 2,
                        occupied[i][1][1] + occupied[i][1][3] / 2)
                       for i in gem_idx]
        for cell_img, rect, hit in collected:
            cx, cy = rect[0] + rect[2] / 2, rect[1] + rect[3] / 2
            if any(abs(cx - gx) < 0.45 * pitch_x
                   and abs(cy - gy) < 0.45 * pitch_y
                   for gx, gy in gem_centers):
                continue
            occupied.append((cell_img, rect))
            hits.append(hit)
    return occupied, hits


# Essence tab geometry (measured on Pierre's screenshot 2026-12-19,
# 1945x814 downscale of 3440x1440): cells ~64px, pitch ~78x83px at
# 1440p — tighter than generic stash tabs (70x68 @ 80x90). Splitting
# merged navy components at stash pitch drifts progressively, so
# right-column (Perfect) essences land misaligned or get no slot at
# all: 9 unrecognized live, mostly Perfect tier, while the same
# cells match essence templates at 0.83-0.95 when correctly aligned
# at essence pitch. Same cure as the gem tab: sweep the grid.
ESSENCE_CELL = 64.0
ESSENCE_PITCH_X = 78.0
ESSENCE_PITCH_Y = 83.0


def _essence_grid_sweep(img, occupied, hits, names, matrix, coarse,
                        template_meta):
    """Re-scan the Essence tab grid at true essence pitch.

    Triggered only when >=6 essences already matched in the stash
    panel (left side) — that layout (two 4-column tier blocks) is
    Essence-tab-specific, so inventory/reward scans never sweep.
    Grid phase is fit from anchor centers, then refined by essence
    template score; every grid cell is matched against essence
    templates only, ghost-dim cells rejected (empty slots carry dim
    placeholder art). Sweep hits replace drifted/duplicate slots at
    the same center; existing hits the sweep doesn't confirm are
    kept (never lose a match to the sweep).
    """
    scale = img.size[1] / _REF_H
    cell = ESSENCE_CELL * scale
    pitch_x, pitch_y = ESSENCE_PITCH_X * scale, ESSENCE_PITCH_Y * scale
    anchors = [(occupied[i][1][0] + occupied[i][1][2] / 2,
                occupied[i][1][1] + occupied[i][1][3] / 2)
               for i, h in enumerate(hits)
               if h is not None and "Essence of " in h[0]
               and occupied[i][1] is not None
               and occupied[i][1][0] < img.width * 0.3
               and not _ghost_dim(occupied[i][0], "Essence of ")]
    if len(anchors) < 6 or not template_meta:
        return occupied, hits
    ess_idx = [i for i, m in enumerate(template_meta)
               if "Essence of " in m.get("name", "")]
    if not ess_idx:
        return occupied, hits
    np = _require_numpy()

    def phase_of(values, pitch):
        # Circular median of centers modulo pitch.
        mods = sorted(v % pitch for v in values)
        return mods[len(mods) // 2]

    phase_y = phase_of([a[1] for a in anchors], pitch_y)
    min_cy = min(a[1] for a in anchors) - pitch_y
    max_cy = max(a[1] for a in anchors) + pitch_y
    ys, y = [], phase_y
    while y < min_cy:
        y += pitch_y
    while y <= max_cy:
        if y > img.height * 0.08:
            ys.append(y)
        y += pitch_y

    def cell_at(cx, cy):
        return img.crop((int(cx - cell / 2), int(cy - cell / 2),
                         int(cx + cell / 2), int(cy + cell / 2)))

    ess_matrix = matrix[ess_idx]
    # The two tier blocks are placed independently: on Pierre's
    # screenshot their grid phases differ by ~11px at 1440p, so a
    # single-phase grid aligns one block and misses the other.
    # Fit phase per block (split at the panel's middle gap), then
    # per-cell offset search absorbs anchor-rect drift.
    split_x = img.width * 0.145
    blocks = [([a for a in anchors if a[0] < split_x],
               img.width * 0.01, split_x),
              ([a for a in anchors if a[0] >= split_x],
               split_x, img.width * 0.265)]
    offsets = [o * scale for o in (-10, -5, 0, 5, 10)]
    collected = []  # (cell70, rect70, hit)
    for block_anchors, x_lo, x_hi in blocks:
        if len(block_anchors) < 3:
            continue
        phase_x = phase_of([a[0] for a in block_anchors], pitch_x)
        xs, x = [], phase_x
        while x < x_lo:
            x += pitch_x
        while x < x_hi:
            xs.append(x)
            x += pitch_x
        for cy in ys:
            for cx in xs:
                # Ghost-check the CENTERED cell first: offset
                # crops can pull bright neighbour art into a
                # ghost slot and clear the bar (2026-12-20
                # 2.9 ex ghost beside the bright 8.1 ex slot).
                if _ghost_dim(cell_at(cx, cy), "Essence of "):
                    continue
                # Offset search by essence-template vector score
                # (batched), then one full match_cell at the best
                # offset for name/tier resolution.
                cells = [cell_at(cx + ox, cy + oy)
                         for oy in offsets for ox in offsets]
                vecs = _full_vectors(cells)
                scores = (vecs @ np.ascontiguousarray(ess_matrix.T)).max(axis=1)
                order = np.argsort(-scores)
                best_hit = None
                for k in order[:3]:
                    c = cells[k]
                    if _ghost_dim(c, "Essence of ") \
                            or not _cell_occupied(c):
                        continue
                    hit = match_cell(
                        c, names, matrix, coarse,
                        threshold=ESSENCE_REFINED_THRESHOLD,
                        allowed=ess_idx)
                    if hit and (best_hit is None
                                or hit[1] > best_hit[2][1]):
                        oy = offsets[k // len(offsets)]
                        ox = offsets[k % len(offsets)]
                        best_hit = (cx + ox, cy + oy, hit)
                if best_hit is None:
                    continue
                bx, by, hit = best_hit
                # Store the generic 70x68 slot rect/cell (labels +
                # stack count OCR expect it); matching used the
                # 64px essence cell.
                w, h = int(_SLOT_W * scale), int(_SLOT_H * scale)
                rect = (int(bx - w / 2), int(by - h / 2), w, h)
                cell_img = img.crop((rect[0], rect[1],
                                     rect[0] + w, rect[1] + h))
                collected.append((cell_img, rect, hit))
    if len(collected) < 6:
        return occupied, hits
    print(f"[stash] essence grid sweep: {len(collected)} essences "
          f"at essence pitch")
    sweep_centers = [(r[0] + r[2] / 2, r[1] + r[3] / 2)
                     for _c, r, _h in collected]
    keep = []
    for i, (_c, rect) in enumerate(occupied):
        if rect is None:
            keep.append(i)
            continue
        cx, cy = rect[0] + rect[2] / 2, rect[1] + rect[3] / 2
        if any(abs(cx - sx) < 0.45 * pitch_x
               and abs(cy - sy) < 0.45 * pitch_y
               for sx, sy in sweep_centers):
            continue  # replaced by the aligned sweep hit
        keep.append(i)
    occupied = [occupied[i] for i in keep]
    hits = [hits[i] for i in keep]
    for cell_img, rect, hit in collected:
        occupied.append((cell_img, rect))
        hits.append(hit)
    return occupied, hits


# --------------------------------------------------------------------------
# Grid detection (auto) + manual calibration
# --------------------------------------------------------------------------

def _line_profile(gray, axis: int):
    """Edge strength profile: mean abs diff along axis, per line position."""
    np = _require_numpy()
    diff = np.abs(np.diff(gray, axis=axis))
    return diff.mean(axis=1 - axis)


def _best_periodicity(profile, lo: int, hi: int, cell_min=36, cell_max=120):
    """Find (cell_size, offset, score) maximizing edge strength at grid lines.

    Only lines inside [lo, hi) count. Score is mean edge strength on the
    lines minus the overall mean, so uniform noise scores ~0.
    """
    np = _require_numpy()
    region = profile[lo:hi]
    base = float(region.mean())
    best = (0, 0, -1e9)
    for cell in range(cell_min, cell_max + 1):
        # For each offset, lines at offset, offset+cell, ... (region coords).
        # Reshape trick: pad to a multiple of cell, sum columns.
        n = (len(region) + cell - 1) // cell
        padded = np.zeros(n * cell, dtype=np.float64)
        padded[:len(region)] = region
        col_sums = padded.reshape(n, cell).sum(axis=0)
        counts = np.full(cell, n, dtype=np.float64)
        # Last partial row: offsets >= len(region) % cell miss one line.
        rem = len(region) % cell
        if rem:
            counts[rem:] -= 1
        means = col_sums / np.maximum(counts, 1)
        offset = int(np.argmax(means))
        score = float(means[offset]) - base
        # Prefer more lines (smaller cells) only via a tiny tie-break;
        # real stash cells at 1440p are ~55-75px, quad tab ~28-38px.
        if score > best[2]:
            best = (cell, lo + offset, score)
    return best


def detect_grid(img) -> dict | None:
    """Auto-detect stash grid {x, y, cell_size, cols, rows} or None.

    Heuristic: stash panel is on the left half; cell borders form a
    periodic line pattern. We search cell size/offset maximizing border
    edge strength for both axes with a shared cell size, then count
    contiguous strong lines to get cols/rows (12 or 24 expected).
    """
    np = _require_numpy()
    gray = np.asarray(img.convert("L"), dtype=np.float32)
    height, width = gray.shape
    # Stash occupies left-center; avoid the right side (inventory/vendor).
    x_hi = int(width * 0.62)
    col_profile = _line_profile(gray, axis=1)   # vertical lines, per x
    row_profile = _line_profile(gray, axis=0)   # horizontal lines, per y

    # Score every candidate cell size on both axes combined.
    best = None  # (score, cell, x0, y0)
    for cell in range(28, 121):
        cx = _best_periodicity(col_profile, 0, x_hi, cell, cell)
        cy = _best_periodicity(row_profile, 0, height, cell, cell)
        score = cx[2] + cy[2]
        if best is None or score > best[0]:
            best = (score, cell, cx[1], cy[1])
    score, cell, x0, y0 = best
    if score < 6.0:  # no convincing periodic grid (tuned on synthetic)
        return None

    def count_lines(profile, start, limit):
        """Count grid lines from start while line strength stays strong."""
        lines = []
        pos = start
        while pos < limit:
            window = profile[max(pos - 2, 0):pos + 3]
            lines.append(float(window.max()) if len(window) else 0.0)
            pos += cell
        if not lines:
            return 0, start
        strong = max(lines) * 0.45
        # Trim weak lines at both ends (outside the panel).
        first = next((i for i, v in enumerate(lines) if v >= strong), 0)
        last = len(lines) - 1 - next(
            (i for i, v in enumerate(reversed(lines)) if v >= strong), 0)
        return last - first, start + first * cell  # cells = lines - 1

    cols, gx = count_lines(col_profile, x0, x_hi)
    rows, gy = count_lines(row_profile, y0, height)
    if cols < 6 or rows < 6 or cols > 30 or rows > 30:
        return None
    # Grid origin = first border line; cell (0,0) starts just after it.
    return {"x": int(gx), "y": int(gy), "cell_size": int(cell),
            "cols": int(cols), "rows": int(rows)}


def grid_from_config(cfg: dict) -> dict | None:
    grid = cfg.get("stash_grid")
    if not grid:
        return None
    try:
        return {"x": int(grid["x"]), "y": int(grid["y"]),
                "cell_size": int(grid["cell_size"]),
                "cols": int(grid["cols"]), "rows": int(grid["rows"])}
    except (KeyError, TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# Stack-number OCR (best effort)
# --------------------------------------------------------------------------

def _stack_crop(cell_rgb, corner: str):
    """Clamped stack-number corner crop, or None for degenerate cells.

    Regression fix: a tiny/odd cell made ch=0 and PIL crop raised
    ValueError ('lower' less than 'upper'), killing the scan thread.
    """
    w, h = cell_rgb.size
    if w < 8 or h < 8:
        return None
    # Digits sit at the very top-left (~14px tall in a 69x67 cell);
    # 0.62 wide leaves room for 3-digit stacks (e.g. 631 Exalted),
    # 0.34 tall keeps most icon art out of the crop.
    cw = max(4, min(int(w * 0.62), w))
    ch = max(4, min(int(h * 0.34), h))
    if corner == "tl":
        box = (0, 0, cw, ch)
    else:
        box = (0, h - ch, cw, h)
    if box[2] <= box[0] or box[3] <= box[1]:
        return None
    return cell_rgb.crop(box)


def _parse_stack_value(text: str) -> int | None:
    digits = re.sub(r"\D", "", text or "")
    # Sanity cap: special-tab stacks can be big (631 Exalted seen),
    # but 5+ digit reads are OCR fragment joins gone wrong
    # (Essence tab once summed to x166 from misreads).
    if digits and len(digits) <= 4:
        value = int(digits)
        if 1 < value <= 5000:
            return value
    return None


def _prep_count_crop(crop, denoise: bool = False):
    """Binarize a stack-number crop to black digits on white, 4x.

    In game the count is near-white, low-saturation text over dark
    navy + saturated icon art. Windows OCR is document-trained and
    reads light-on-dark small digits poorly, so keep only near-white
    low-saturation pixels (digit ink; icon highlights are saturated)
    as black on white. Verified visually on Pierre's currency-tab
    screenshot: digits come out crisp, icon art mostly vanishes.

    denoise=True additionally drops ink components that don't look
    like digits (too short / too wide / too small). Bright gold icons
    (Divine, Exalted, Chaos) leave near-white highlight blobs next
    to the digits that survive binarization and make OCR reject or
    misread exactly those stacks (Pierre, 2026-12-19: Divine x11,
    Exalted x855, Chaos x21 all stayed count 1 while clean tiles
    read fine). Digit components in a 42x22 crop are ~13px tall,
    4-10px wide, area >=29; the noise blobs are 4-6px tall. Used
    only as a retry for unread priced stacks, because merged-digit
    components can be wider than a single digit and would be lost.
    """
    Image = _require_pil()
    np = _require_numpy()
    a = np.asarray(crop.convert("RGB")).astype(np.int16)
    mn, mx = a.min(axis=2), a.max(axis=2)
    ink = (mn > 140) & ((mx - mn) < 45)
    if denoise:
        ink = _digit_components_only(ink)
    out = np.where(ink, 0, 255).astype(np.uint8)
    img = Image.fromarray(out, "L").convert("RGB")
    # Scale to the canonical 1440p tile height (88px): a 1080p
    # crop is 32x18, and 4x = 128x72 tiles are too small for
    # Windows OCR (counts fell back to 1). 1440p crop 42x22 -> 4x
    # unchanged; 1080p -> 5x = 160x90, same tile OCR reads.
    factor = max(4, round(88 / max(1, img.height)))
    return img.resize((img.width * factor, img.height * factor),
                      Image.NEAREST)


def _digit_components_only(ink):
    """Keep only digit-shaped connected components of a binary mask."""
    np = _require_numpy()
    height, width = ink.shape
    seen = np.zeros_like(ink)
    keep = np.zeros_like(ink)
    min_h = 0.45 * height
    max_w = 0.38 * width
    min_area = max(8, 0.012 * height * width)
    for y0 in range(height):
        for x0 in range(width):
            if not ink[y0, x0] or seen[y0, x0]:
                continue
            stack = [(y0, x0)]
            seen[y0, x0] = True
            pts = []
            while stack:
                cy, cx = stack.pop()
                pts.append((cy, cx))
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        ny, nx = cy + dy, cx + dx
                        if (0 <= ny < height and 0 <= nx < width
                                and ink[ny, nx] and not seen[ny, nx]):
                            seen[ny, nx] = True
                            stack.append((ny, nx))
            ys = [p[0] for p in pts]
            xs = [p[1] for p in pts]
            comp_h = max(ys) - min(ys) + 1
            comp_w = max(xs) - min(xs) + 1
            if comp_h >= min_h and comp_w <= max_w \
                    and len(pts) >= min_area:
                for cy, cx in pts:
                    keep[cy, cx] = True
    return keep


# Digit glyph templates (12x16, digits 0-9) extracted from Pierre's
# currency-tab screenshot 2026-12-19: denoised ink components of known
# stacks (Divine x11, Exalted x631, Chaos x21, Regal x10...), averaged
# per digit. Windows OCR reads the plain count sheet but returns
# 0 words for the denoised sheet even though it is visually perfect
# (crisp digits, noise gone — verified by rendering it), so counts
# are read by template-matching digit components first (leave-one-out
# 33/33 glyphs, correlation >=0.91 on currency tab) and OCR is only
# a fallback for cells the template reader rejects.
_DIGIT_TEMPLATES_B64 = (
    "AAAAtf////+1AAAAAACR6v/////qkQAAAHbmn3h4eKv/5nYAAN//SgAAAGD//98AKOTfPgAAAFHj/98A9/47AgAAAANQ/98A//81AAAAAABK//jH//81AAAAAABK//////81AAAAAABK//////9hEAAAAABK//jH////SgAAAABK/98A////SgAAAABK/98AWOr/SgAAAD/B/98AAN//ny0AAGD/5nYAAKDw/41ISI3qkQAAAADK//////+1AAAAAAASJUOHxv//////oqWzwMrd7///////8fPVuJCt0Pn/////p6d8UB5bo/T/////AAAAAABLnPT/////AAAAAABLnPT/////AAAAAABLnPT/////AAAAAABLnPT/////AAAAAABLnPT/////AAAAAABLnPT/////AAAAAABLnPT/////AAAAAABLnPT/////AAAAAABLnPT/////AAAAAABLnPT/////AAAAAABLnPT/////AAAAAABLnPT/////AID////////UKwAAt9vvs42N5//zw1wA///eXC0taLz//8OHp6eLHAAAAID/////AAAAAAAAAID//+vXAAAAAAAAAID//4QIAAAAAAAAAID//4AAAAAAAAAafsvroEcAAAAAAAAr1P/aShMAAAAAABxZ3eOmIgAAAAABB4T++HwAAAAAAAAks+vbTBQAAAAAAFS28KxJDwAAAAAAeLz//7x4eHh4eHh4////////////////////////////////AID////////UKwAA5/Lvsl0/2P/763QA///YPgwHIZT//4AAODguCQAAAID//4AAAAAAAAAfmNv//4AAAAAAAFS28P/idCwAAAAUZLz////UKwAAAAAQT2yO6P/rnEQAAAAAAAAXccP//7x4AAAAAAAAAID/////AAAAAAAAAID/////AAAAAAAAAID//9u3AAAAAAAJLpz//4AAAAAHIShM2//43WwAGBg/2P/76+fAJwAA///////UKwAAAAAAAAAAAAAV6v+bMQAAAAAAADrp/P9uBAAAAAAAAED///9qAAAAAAAAU9T///+QJgAAAABr1NFX8P94DgAAAACV/78V6v9qAAAAAHHUwE4V6v9qAAAAAL//lQAV6v9qAAAAeNy5TwAV6v9qAAAA//+naGh08/+naGho/////////////+mnt7e3t7e8+f/jxIkAAAAAAAAV6v+bMQAAAAAAAAAV6v+UKgAAAAAAAAAV6v9qAAAAAAAAAAAV6v9qAAAAAID//////////4AAAID//////////4AAAIDbTCgoKCgoKBQAx+PUKwAAAAAAAAAA///UKwAAAAAAAAAA///wtqenp6eLHAAAaGhoaLT////uqUwAAAAAADyO6P///4AAAAAAAAAXccP//7x4AAAAAAAAAID/////AAAAAAAAAID/////AAAAAAAAAID//9u3AAAAAAAJLpz//4AAAAAHIShM2//43mwAGBg/2P/76+fAJwAA///////UKwAAAAAAAAAAAED/////ry8AAAAAYO3/////992tAAB+6P/tOigoKE6/AJXo/80zBQAAAAoqAL//szYAAAAAAAAAAL//lQAAAAAAAAAAAL//1JeXl5eXdzgAh+H//914eN3/5pIA////zWUAAGXN/914////lQAAAACV////////lQAAAABu2P//t+3/lQAAAABErv//AL//rCoAAACV//HHAL///78AAACV/78AAK31/8UYGBif9a0AAACV////////lQAA////////////////////////////////KCg6gV46gcn//5QoAAAEFw4EF47//4AAAAAAAAAfmNvgZyQAAAAAAAAr1P/UKwAAAAAAAEyp7v/UKwAAAAAAAID//7xjFAAAAAAAAID//4AAAAAAAAARVrTuqUwAAAAAAAAr1P/UKwAAAAAAACRn4NuYHwAAAAAAAID//4AAAAAAAAAAKJT//4AAAAAAAAAA///763QAAAAAAAAA///UKwAAAAAAAAAAAAAAIN//////YAAAAJfz9P3/////95cAAJ//4TEUFDHh//frAJ//3yAAAAMYqf//AJ//6nAiABu/8awkAJ/////jgyDf/58AACCA////69H4gCAAAAAWVOb/////YAAAAABGxPb/////1XUAAHDQ6GJLS2Lo/+Kzq9++SQoAACDf//////+fAAAAAAtQwf/////ZiBMAAAAAn///a8f/3yAAABKB1v//AJ//8JqLi5rw/8pzAE9/j++vf39/f08AAAAAav////9qAAAAAACH8f/////xhwAAAKHupigoKMn/7qEAx/H/lQAAACqs/78A////lQAAAACV/+23////lQAAAACV////////lQAAAACV////eN3/lQAAAACV////AL//x3h4eHjH////AHGXwv/2oJfU/+WXAAAARqeaDgCV/78AAAAAAAAAADaz/78AAAAAAAAAAL//6JUAKCgoFwooKMn/lQAA5/n/n1L//+3nhwAAAL///////0AAAAAA"
)
_DIGIT_TEMPLATES = None


def _digit_templates():
    global _DIGIT_TEMPLATES
    if _DIGIT_TEMPLATES is None:
        import base64
        np = _require_numpy()
        raw = base64.b64decode(_DIGIT_TEMPLATES_B64)
        arr = np.frombuffer(raw, dtype=np.uint8).reshape(10, 192)
        _DIGIT_TEMPLATES = arr.astype(np.float32) / 255.0
    return _DIGIT_TEMPLATES


def _ink_components(ink):
    """Connected components of a binary mask, sorted left-to-right.

    Returns [(x0, y0, x1, y1), ...] bounding boxes.
    """
    height, width = ink.shape
    seen = [[False] * width for _ in range(height)]
    rows = ink.tolist()
    comps = []
    for y0 in range(height):
        for x0 in range(width):
            if not rows[y0][x0] or seen[y0][x0]:
                continue
            stack = [(y0, x0)]
            seen[y0][x0] = True
            minx = maxx = x0
            miny = maxy = y0
            while stack:
                cy, cx = stack.pop()
                minx = min(minx, cx); maxx = max(maxx, cx)
                miny = min(miny, cy); maxy = max(maxy, cy)
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        ny, nx = cy + dy, cx + dx
                        if (0 <= ny < height and 0 <= nx < width
                                and rows[ny][nx] and not seen[ny][nx]):
                            seen[ny][nx] = True
                            stack.append((ny, nx))
            comps.append((minx, miny, maxx + 1, maxy + 1))
    return sorted(comps)


def _digit_scores(cell_rgb):
    """Per-component digit-template correlations, or None.

    One 10-score row per segmented digit component in the
    top-left corner, left to right. Shared by the strict
    template reader and the OCR cross-check below.
    """
    try:
        crop = _stack_crop(cell_rgb, "tl")
        if crop is None:
            return None
        Image = _require_pil()
        np = _require_numpy()
        a = np.asarray(crop.convert("RGB")).astype(np.int16)
        mn, mx = a.min(axis=2), a.max(axis=2)
        ink = _digit_components_only((mn > 140) & ((mx - mn) < 45))
        comps = _ink_components(ink)
        if not comps or len(comps) > 4:
            return None
        templates = _digit_templates()
        t = templates - templates.mean(axis=1, keepdims=True)
        t_norm = np.linalg.norm(t, axis=1)
        rows = []
        for x0, y0, x1, y1 in comps:
            glyph = Image.fromarray(
                (ink[y0:y1, x0:x1] * 255).astype(np.uint8)).resize(
                    (12, 16), Image.BILINEAR)
            vec = np.asarray(glyph, dtype=np.float32).ravel() / 255.0
            v = vec - vec.mean()
            denom = t_norm * np.linalg.norm(v)
            rows.append((t @ v) / np.maximum(denom, 1e-9))
        return rows
    except Exception:  # noqa: BLE001 - best effort, OCR fallback next
        return None


def read_stack_count(cell_rgb) -> int | None:
    """Stack count by digit-template matching, or None if unsure.

    A read is accepted only if every digit correlates >=0.75
    with a >=0.12 margin over the runner-up — misaligned cells
    (essence-tab ghosts) score far below that and fall through
    to OCR / count 1 instead of inventing a number.
    """
    rows = _digit_scores(cell_rgb)
    if not rows:
        return None
    np = _require_numpy()
    # 1080p glyphs are rendered smaller/bolder than the 1440p
    # templates: correct digits score ~0.63 (68/8/21 on Pierre's
    # 2026-12-21 second-monitor shot) vs >=0.91 at 1440p, so the
    # 0.75 bar rejected every stack -> unit prices. Small cells
    # (<64px, i.e. below ~1280p) use 0.60; margin gate unchanged.
    bar = 0.60 if cell_rgb.size[1] < 64 else 0.75
    digits = []
    for scores in rows:
        order = np.argsort(-scores)
        best, second = float(scores[order[0]]), float(scores[order[1]])
        if best < bar or best - second < 0.12:
            return None
        digits.append(str(int(order[0])))
    value = int("".join(digits))
    return value if 1 <= value <= 5000 else None


def _ocr_count_plausible(cell_rgb, value: int) -> bool:
    """Cross-check an OCR stack count against digit templates.

    Pierre 2026-12-20: 38x Greater Essence of Abrasion pill read
    1.36 div — the count OCR had inflated 38 to ~89
    (0.01522 div x 89 = 1.36) and nothing validated it. OCR
    counts were accepted blindly whenever the strict template
    reader was unsure. Now: when the segmented digit components
    line up 1:1 with the OCR digits, every OCR digit must score
    within 0.05 of the template best for its component (a real
    3 does not template-match 8). Length mismatch (noise digit,
    Regal x110) or no components: accept — denoised pass /
    majority vote still guard those, and blank synthetic cells
    in tests must not reject OCR.
    """
    rows = _digit_scores(cell_rgb)
    text = str(value)
    if not rows or len(rows) != len(text):
        return True
    for scores, ch in zip(rows, text):
        if float(scores[int(ch)]) < float(scores.max()) - 0.05:
            return False
    return True


def _count_digit_score(cell_rgb, value: int) -> float:
    """Summed template correlation of a count's digits (-inf if
    the component layout doesn't line up with the digits)."""
    rows = _digit_scores(cell_rgb)
    text = str(value)
    if not rows or len(rows) != len(text):
        return float("-inf")
    return sum(float(s[int(ch)]) for s, ch in zip(rows, text))


def _build_count_sheet(prepped):
    """Tile prepped count crops into a full-size OCR sheet.

    prepped: [(cell_index, crop_img)] in tile order. Returns
    (sheet, tile_w, tile_h, cols, content_rows).

    The sheet is always at least COUNT_SHEET_MIN_ROWS tile rows tall
    (5x5 tiles = 1060x660 at 1440p, the size Windows OCR demonstrably
    reads); when there are fewer content rows they are REPEATED to
    fill the sheet, so a 2-tile retry gets the same text density as
    the full sheet instead of a sparse 1060x132 strip OCR ignores.
    Tile positions of the first content rows are exactly as before
    (row-major, COUNT_TILE_PAD white separator), so word->cell
    mapping for those rows is unchanged; replica rows map back via
    row % content_rows (see _counts_from_boxes).
    """
    Image = _require_pil()
    pad = COUNT_TILE_PAD
    tile_w = max(c.width for _i, c in prepped) + 2 * pad
    tile_h = max(c.height for _i, c in prepped) + 2 * pad
    cols = max(1, min(COUNT_SHEET_COLS, 2200 // tile_w))
    content_rows = (len(prepped) + cols - 1) // cols
    rows = max(COUNT_SHEET_MIN_ROWS, content_rows)
    sheet = Image.new("RGB", (cols * tile_w, rows * tile_h),
                      (255, 255, 255))
    for row in range(rows):
        src_row = row % content_rows
        for col in range(cols):
            n = src_row * cols + col
            if n >= len(prepped):
                continue  # partial last content row stays partial
            sheet.paste(prepped[n][1],
                        (col * tile_w + pad, row * tile_h + pad))
    return sheet, tile_w, tile_h, cols, content_rows


def _counts_from_boxes(boxes, prepped, tile_w, tile_h, cols,
                       content_rows) -> dict[int, int]:
    """Map OCR word boxes on a count sheet back to cell counts.

    Digit fragments within one tile join left-to-right (OCR may split
    "65" into "6" + "5"). Replica rows (sheet padding repeats) each
    vote separately; the majority value wins, ties go to the earliest
    row — so one replica misreading 110 can't beat two reading 10.
    """
    fragments: dict[tuple[int, int], list[tuple[float, str]]] = {}
    for text, bx, by, bw, bh in boxes or []:
        digits = re.sub(r"\D", "", text or "")
        if not digits:
            continue
        cx, cy = bx + bw / 2, by + bh / 2
        col, row = int(cx // tile_w), int(cy // tile_h)
        if col < 0 or col >= cols or row < 0:
            continue
        n = (row % content_rows) * cols + col
        if 0 <= n < len(prepped):
            fragments.setdefault((prepped[n][0], row),
                                 []).append((bx, digits))
    candidates: dict[int, list[tuple[int, int]]] = {}
    for (i, row), frags in fragments.items():
        joined = "".join(d for _x, d in sorted(frags))
        value = _parse_stack_value(joined)
        if value is not None:
            candidates.setdefault(i, []).append((row, value))
    found: dict[int, int] = {}
    for i, votes in candidates.items():
        tally: dict[int, list[int]] = {}
        for row, value in votes:
            tally.setdefault(value, []).append(row)
        # Most votes wins; tie -> value from the earliest sheet row.
        found[i] = max(tally, key=lambda v: (len(tally[v]),
                                             -min(tally[v])))
    return found


def _ocr_stack_count(cell_rgb, denoise: bool = False) -> int:
    """OCR the top-left stack number of one cell; 1 if unreadable.

    The single tile is repeated into a full 5x5 sheet — a lone
    212x132 tile returns 0 words from Windows OCR every time
    (Pierre's console, 2026-12-19). Never raises: any OCR/crop
    failure -> 1 (counts are best effort, must not crash the scan).
    """
    try:
        from screen_scan import ocr_image_boxes
    except ImportError:
        return 1
    try:
        crop = _stack_crop(cell_rgb, "tl")
        if crop is None:
            return 1
        prepped = [(0, _prep_count_crop(crop, denoise=denoise))]
        sheet, tile_w, tile_h, cols, content_rows = \
            _build_count_sheet(prepped)
        boxes = ocr_image_boxes(sheet, lossless=True)
        found = _counts_from_boxes(boxes, prepped, tile_w, tile_h,
                                   cols, content_rows)
        return found.get(0, 1)
    except Exception as e:  # noqa: BLE001 - best effort, but LOUD
        print(f"[stash] per-slot count OCR failed: {e!r}")
        return 1


def ocr_stack_counts(cell_imgs, ocr_boxes_fn=None,
                     timeout: float = STACK_OCR_TIMEOUT,
                     priority=None) -> list[int]:
    """Stack counts for many cells, batched OCR first, per-slot fallback.

    All top-left number crops are binarized (black digits on white,
    see _prep_count_crop), tiled into ONE sheet with wide white
    separators, OCR'd once (lossless PNG), and word boxes mapped back
    to cells by center. Then a denoised top-left pass over ALL cells
    (bright-icon highlight blobs make OCR reject Divine/Exalted/Chaos
    stacks, and a noise digit can inflate a read — Regal x10 read as
    x110 — so denoised reads overwrite plain ones), then remaining
    unread cells get batched bottom-left passes. Every sheet is
    padded/repeated to full 5-row size (_build_count_sheet): sparse
    retry sheets return 0 words from Windows OCR. Sheets are saved
    to ocr_debug.png / ocr_debug_denoised.png so Pierre can send
    them if counts still fail.

    Fallback: priced cells still at count 1 after the batched passes
    (or every cell, if the batched passes read nothing at all — the
    earlier 2026-12-19 failure mode) are retried per-slot, denoised
    first, under a hard deadline. Correctness over speed for counts,
    but total stays bounded.
    Any failure/timeout -> counts of 1, never raises.
    """
    counts = [1] * len(cell_imgs)
    if not cell_imgs:
        return counts
    if ocr_boxes_fn is None:
        try:
            from screen_scan import ocr_image_boxes
            ocr_boxes_fn = lambda sheet: ocr_image_boxes(  # noqa: E731
                sheet, lossless=True)
        except ImportError:
            return counts
    # Primary: digit-template reader (deterministic, no OCR). It
    # reads exactly the stacks Windows OCR rejects on the denoised
    # sheet (Divine/Exalted/Chaos/Regal). OCR below only fills cells
    # the template reader was unsure about.
    template_read = 0
    unread = []
    for i, cell in enumerate(cell_imgs):
        value = read_stack_count(cell)
        if value is not None:
            counts[i] = value
            template_read += 1
        else:
            unread.append(i)
    print(f"[stash] digit-template counts: {template_read}/"
          f"{len(cell_imgs)} read {counts}")
    if template_read == len(cell_imgs):
        return counts
    deadline = time.monotonic() + timeout
    pending = unread
    priority_set = set(priority) if priority is not None else None
    # Denoised top-left pass BEFORE the bottom-left pass, so a
    # bottom-left misread (tier numeral / icon art) can't lock in a
    # wrong count for a priced stack whose real number is top-left.
    # It covers ALL cells, not just unread priced ones: it fills the
    # sheet to the density OCR reads, and its reads overwrite plain
    # ones (noise-digit inflation like Regal x110 -> x10).
    passes = (("tl", False), ("tl", True), ("bl", False), ("bl", True))
    ocr_read: set[int] = set()  # cells filled by plain OCR this run
    for pass_no, (corner, denoise) in enumerate(passes):
        if time.monotonic() > deadline:
            break
        if not pending and pass_no >= 2:
            break  # tl + tl-denoised done and everything read
        if corner == "tl" and denoise:
            # Denoised reads overwrite plain-OCR reads (noise-digit
            # inflation, Regal x110 -> x10) but never template reads.
            targets = sorted(set(pending) | ocr_read)
        elif denoise and priority_set is not None:
            targets = [i for i in pending if i in priority_set]
        else:
            targets = list(pending)
        if not targets:
            continue
        crops = [(i, _stack_crop(cell_imgs[i], corner)) for i in targets]
        crops = [(i, c) for i, c in crops if c is not None]
        if not crops:
            continue
        prepped = [(i, _prep_count_crop(c, denoise=denoise))
                   for i, c in crops]
        sheet, tile_w, tile_h, cols, content_rows = \
            _build_count_sheet(prepped)
        if corner == "tl":
            try:
                sheet.save(OCR_DEBUG_DENOISED_PATH if denoise
                           else OCR_DEBUG_PATH)
            except OSError:
                pass
        # Hard timeout in a daemon thread: a hung OCR -> counts of 1.
        result: dict = {}

        def _work():
            try:
                result["boxes"] = ocr_boxes_fn(sheet)
            except Exception as e:  # noqa: BLE001 - best effort
                result["boxes"] = []
                result["error"] = e

        worker = threading.Thread(target=_work, daemon=True)
        worker.start()
        worker.join(max(0.1, deadline - time.monotonic()))
        if worker.is_alive():
            print("[stash] count OCR timed out; counts default to 1")
            break
        if "error" in result:
            print(f"[stash] count OCR failed: {result['error']!r}")
        found = _counts_from_boxes(result.get("boxes", []), prepped,
                                   tile_w, tile_h, cols, content_rows)
        # Cross-check top-left OCR counts against digit templates
        # (38 read as 89 inflated a pill to 1.36 div, 2026-12-20).
        # Bottom-left reads have no template layout to check.
        if corner == "tl":
            rejected = {i: v for i, v in found.items()
                        if not _ocr_count_plausible(cell_imgs[i], v)}
            if rejected:
                print(f"[stash] count OCR rejected implausible "
                      f"{sorted(rejected.items())}")
                found = {i: v for i, v in found.items()
                         if i not in rejected}
        label = corner + ("-denoised" if denoise else "")
        print(f"[stash] count OCR ({label}): "
              f"{len(result.get('boxes', []))} words, "
              f"{len(found)} counts read {sorted(found.items())}")
        for i, value in found.items():
            if denoise and corner == "tl" and i in ocr_read \
                    and counts[i] != value \
                    and len(str(counts[i])) == len(str(value)):
                # Plain vs denoised disagree on the same digits:
                # keep whichever the digit templates support
                # (denoised used to win blindly). Length-changing
                # corrections (Regal x110 -> x10) still win.
                if _count_digit_score(cell_imgs[i], counts[i]) >= \
                        _count_digit_score(cell_imgs[i], value):
                    continue
            counts[i] = value
            if not denoise:
                ocr_read.add(i)
        pending = [i for i in pending if i not in found]
    # Fallback: priced stacks still at 1 (or everything, if batched
    # OCR read nothing at all) -> per-slot retry, denoised first,
    # most valuable first, bounded by a hard deadline.
    # Per-slot OCR is slow and, on Pierre's machine, reads nothing
    # (single-tile sheets return 0 words) — only use it when the
    # template reader + batched OCR read nothing at all.
    if all(c == 1 for c in counts) and priority is not None:
        order = [i for i in priority if 0 <= i < len(cell_imgs)]
    elif all(c == 1 for c in counts):
        order = list(range(len(cell_imgs)))
    else:
        order = []
    if order and len(cell_imgs) > 1:
        fallback_deadline = time.monotonic() + timeout
        print(f"[stash] per-slot count fallback for {len(order)} "
              f"unread priced stacks: {order}")
        for i in order:
            if time.monotonic() > fallback_deadline:
                print("[stash] per-slot fallback deadline hit")
                break
            value = _ocr_stack_count(cell_imgs[i], denoise=True)
            if value == 1:
                value = _ocr_stack_count(cell_imgs[i])
            if value != 1 and not _ocr_count_plausible(
                    cell_imgs[i], value):
                print(f"[stash] per-slot count OCR rejected "
                      f"implausible x{value} for cell {i}")
                value = 1
            counts[i] = value
    return counts


# --------------------------------------------------------------------------
# Generic slot detection (any special tab: Currency, Expedition, Abyss...)
# --------------------------------------------------------------------------
# Calibrated on Pierre's real 3440x1440 currency-tab screenshot
# (2026-12-19): occupied slot interiors are dark navy blue, ~70x68 px,
# pitch ~80 px horizontal / ~90 px vertical, but slot GROUPS are placed
# independently (no single global grid origin). So: find navy regions,
# morphologically close small gaps (icon art punches holes in the navy),
# take connected components, then split merged components into cells by
# the known pitch. Empty slots are dark grey, not navy, so they don't
# appear. Geometry scales with screen height (UI scale), reference 1440.

_REF_H = 1440.0
# Inventory grid (right panel, below equipment): fractions of screen.
INVENTORY_REGION = (0.72, 0.52, 1.0, 0.81)
_SLOT_W, _SLOT_H = 70.0, 68.0      # interior size at 1440p
_PITCH_X, _PITCH_Y = 80.0, 90.0    # slot pitch at 1440p
# Inventory grid geometry differs from stash tabs (measured on
# Pierre's 3440x1440 screenshots: grid lines every ~70px both axes,
# interiors ~66px). Splitting merged navy components with the stash
# pitch (80x90) misaligns inventory rows progressively, and wide/
# dark icons (Alchemy, Armourer's Scrap, Arcanist's Etcher in the
# bottom row) fell below match threshold while centered essences
# still matched (2026-12-19).
INVENTORY_GEOMETRY = (70.0, 68.0, 70.5, 70.0)  # slot w/h, pitch x/y
# Reward windows (Ritual Favours, Expedition rewards): bare icons in
# a navy grid, names only on hover — Ctrl+F icon-matches this region
# (left/center of screen, inventory panel excluded) so Pierre can
# see prices on the rewards and pick the best one. Geometry measured
# on his Ritual screenshot (2032x834 downscale of 3440x1440: cell
# ~42px, pitch ~43px -> ~72/74 at 1440p reference). With stash
# geometry (80x90 pitch) the omen cell misaligned and matched
# nothing; (72,72,74,74) reads Omen of Bartering at 0.88-0.92.
REWARD_REGION = (0.02, 0.03, 0.72, 0.97)
REWARD_GEOMETRY = (72.0, 72.0, 74.0, 74.0)  # slot w/h, pitch x/y
# Every mechanic reward/vendor window is the same navy icon grid at
# a slightly different cell size/position (Ritual Favours measured
# 72/74; stash tabs 70x68 @ 80x90 pitch; inventory/vendor grids
# ~70 @ 70; compact choice windows smaller, large loot windows
# bigger). Ctrl+F tries each geometry over the left/center region
# (inventory panel excluded) and merges by slot overlap, best
# match score wins — so Ritual, Expedition vendors/logbooks,
# Breach/Abyss/Delirium/Incursion/Ultimatum/Sekhemas/Simulacrum
# reward grids and strongbox-style loot grids all get labels
# without per-mechanic calibration. Named-list windows (vendor
# lists, trial choices with printed names) are covered by the
# OCR name pass in overlay.scan_screen.
REWARD_GEOMETRIES = [
    # True Favours pitch FIRST (Ctrl+F speed, 2026-12-19 live ~9s):
    # measured pitch is ~72, not 74 — at pitch 74 split rows drift
    # ~2px/row and the bottom-row omen lands ~20px off at 1440p.
    # Running the true geometry first lets the early-stop in
    # scan_reward_window skip fallback geometries once a window is
    # clearly recognized; compact/large stay as last-resort probes
    # for windows nothing else matched.
    (72.0, 72.0, 72.0, 72.0),
    REWARD_GEOMETRY,
    INVENTORY_GEOMETRY,                        # vendor/inventory
    (_SLOT_W, _SLOT_H, _PITCH_X, _PITCH_Y),   # stash tabs
    (60.0, 60.0, 62.0, 62.0),                  # compact windows
    (84.0, 84.0, 86.0, 86.0),                  # large loot windows
]


def _label_components(mask):
    """Two-pass union-find labeling (no scipy). mask: 2D bool ndarray.

    Returns list of (x0, y0, x1, y1, area) in mask coordinates.
    Runs on a downsampled mask, so pure-Python loops are fine.
    """
    h, w = mask.shape
    labels = [[0] * w for _ in range(h)]
    parent = [0]

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    nxt = 0
    rows = mask.tolist()
    for y in range(h):
        row, lab_row = rows[y], labels[y]
        up = labels[y - 1] if y else None
        for x in range(w):
            if not row[x]:
                continue
            neigh = []
            if x and lab_row[x - 1]:
                neigh.append(lab_row[x - 1])
            if up and up[x]:
                neigh.append(up[x])
            if not neigh:
                nxt += 1
                parent.append(nxt)
                lab_row[x] = nxt
            else:
                keep = min(find(n) for n in neigh)
                lab_row[x] = keep
                for n in neigh:
                    parent[find(n)] = keep
    boxes: dict[int, list] = {}
    for y in range(h):
        for x in range(w):
            lab = labels[y][x]
            if not lab:
                continue
            root = find(lab)
            box = boxes.get(root)
            if box is None:
                boxes[root] = [x, y, x + 1, y + 1, 1]
            else:
                box[0] = min(box[0], x); box[1] = min(box[1], y)
                box[2] = max(box[2], x + 1); box[3] = max(box[3], y + 1)
                box[4] += 1
    return [tuple(b) for b in boxes.values()]


def _binary_closing(mask, k: int):
    """Morphological closing (dilate then erode, kxk square) via
    integral images. Bit-identical to PIL MaxFilter(k)+MinFilter(k)
    (verified on Pierre's screenshot) but ~70x faster: PIL's generic
    rank filters took 1.09s on the stash region, this takes ~15ms.
    Slot geometry is pixel-sensitive, so exactness matters here.
    """
    np = _require_numpy()

    def window_sum(m, pad_value):
        r = k // 2
        p = np.pad(m.astype(np.int32), r, constant_values=pad_value)
        ii = np.zeros((p.shape[0] + 1, p.shape[1] + 1), dtype=np.int32)
        ii[1:, 1:] = np.cumsum(np.cumsum(p, axis=0), axis=1)
        return ii[k:, k:] - ii[:-k, k:] - ii[k:, :-k] + ii[:-k, :-k]

    dilated = window_sum(mask, 0) > 0
    return window_sum(dilated, 1) == k * k


# Single-entry caches keyed by image identity (holding a reference
# so the id can't be reused): Ctrl+F tries 5 geometries on the SAME
# screenshot, and the navy mask / closing / component labeling /
# integral image don't depend on geometry — recomputing them per
# geometry cost ~2s of the reward scan (profiled 2026-12-19).
_DETECT_CACHE: dict = {}
_NAVY_II_CACHE: dict = {}


def _navy_integral(img):
    hit = _NAVY_II_CACHE.get("entry")
    if hit is not None and hit[0] is img:
        return hit[1]
    np = _require_numpy()
    mask = _navy_mask(img)
    ii = np.zeros((mask.shape[0] + 1, mask.shape[1] + 1), dtype=np.int32)
    ii[1:, 1:] = np.cumsum(np.cumsum(mask, axis=0), axis=1)
    _NAVY_II_CACHE["entry"] = (img, (ii, mask.shape))
    return ii, mask.shape


def detect_slots(img, region=(0.0, 0.105, 0.262, 0.86),
                 geometry=None,
                 include_unsnapped: bool = False
                 ) -> list[tuple[int, int, int, int]]:
    """Find occupied slot rectangles (x, y, w, h) in a panel region.

    Generic across special tabs: any navy occupied slot in the region
    (fractions of screen size; default = stash panel, left ~26%).
    Multi-cell slots come back as one big rectangle split by pitch;
    the occupied test filters empty cells. Returns [] if nothing
    found (panel not open?).

    include_unsnapped also returns the raw component-split grid
    slots alongside the navy-snapped ones (reward windows): the
    navy snap maximizes navy interior, which for dark-art items
    (Pierre's dimmed Blood of the Warrior flask, 2026-12-19)
    pulls the slot ~half a cell toward neighbouring empty navy —
    no candidate origin near the true top-left remained, its
    initial flask score was 0.07 (below the alignment gate), and
    the flask never labeled despite scoring 0.52-0.54 / margin
    0.34+ at the true rect. The raw split grid was perfectly
    aligned. Raw slots with almost no navy interior are still
    dropped (panel-texture false detections, as in _refine_slots).
    """
    np = _require_numpy()
    slot_w, slot_h, pitch_x, pitch_y = geometry or \
        (_SLOT_W, _SLOT_H, _PITCH_X, _PITCH_Y)
    width, height = img.size
    scale = height / _REF_H
    x0, y0 = int(width * region[0]), int(height * region[1])
    # Navy components are geometry-independent: cache per screenshot
    # (Ctrl+F re-detects the same image at 5 geometries).
    cache_key = (img.size, tuple(region))
    hit = _DETECT_CACHE.get("entry")
    if hit is not None and hit[0] is img and hit[1] == cache_key:
        components = hit[2]
    else:
        x1, y1 = int(width * region[2]), int(height * region[3])
        if region[0] == 0.0 and region[2] <= 0.27:
            # Stash panel width scales with screen HEIGHT (UI
            # scale), not width: 0.262 of width is the panel edge
            # only on 3440x1440 ultrawide. On 16:9 (1920x1080 /
            # 2560x1440) that cut the panel's right columns off —
            # Unique Collection tab included (Dimityr, Linux,
            # 2026-12-20). Panel edge ~0.63 of height at 1440p
            # reference; cap at half the width so the inventory
            # panel can never enter the stash region. Region
            # bottom 0.86 (was 0.72): tall special-tab pages
            # (unique collection) run below 0.72 of height.
            x1 = max(x1, min(int(width * 0.52), int(height * 0.63)))
        # Crop BEFORE the navy test — full-frame int16 math wasted.
        a = np.asarray(img.crop((x0, y0, x1, y1)))
        # Occupied slot background: navy, or dark red (reward
        # items like Empire's Grasp gloves sit on red).
        mask = _slot_bg_mask_array(a)
        # Close holes punched by icon art (kernel ~15px at 1440p).
        k = max(5, int(round(15 * scale)) | 1)
        closed = _binary_closing(mask, k)
        # Label on a 3x-downsampled mask, scale boxes back up.
        components = _label_components(closed[::3, ::3])
        _DETECT_CACHE["entry"] = (img, cache_key, components)
    ds = 3
    slots = []
    for bx0, by0, bx1, by1, area in components:
        x, y = bx0 * ds + x0, by0 * ds + y0
        w, h = (bx1 - bx0) * ds, (by1 - by0) * ds
        if w < 38 * scale or h < 38 * scale or area * ds * ds < 1100 * scale ** 2:
            continue
        # Split merged groups into pitch-sized cells.
        cols = max(1, round((w + (pitch_x - slot_w) * scale) / (pitch_x * scale)))
        rows = max(1, round((h + (pitch_y - slot_h) * scale) / (pitch_y * scale)))
        for r in range(rows):
            for c in range(cols):
                cx = int(x + c * pitch_x * scale)
                cy = int(y + r * pitch_y * scale)
                slots.append((cx, cy, int(slot_w * scale), int(slot_h * scale)))
    # Dedupe near-identical cells (overlapping components).
    uniq = []
    for s in sorted(slots, key=lambda s: (s[1], s[0])):
        if not any(abs(s[0] - u[0]) < 12 * scale and abs(s[1] - u[1]) < 12 * scale
                   for u in uniq):
            uniq.append(s)
    snapped = _refine_slots(img, uniq, scale)
    if not include_unsnapped:
        return snapped
    ii, (mh, mw) = _slot_bg_integral(img)

    def navy_frac(x, y, w, h):
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(mw, x + w), min(mh, y + h)
        if x1 <= x0 or y1 <= y0:
            return 0.0
        return float(ii[y1, x1] - ii[y0, x1]
                     - ii[y1, x0] + ii[y0, x0]) / ((x1 - x0) * (y1 - y0))

    merged = list(snapped)
    for s in uniq:
        if navy_frac(*s) < 0.06:
            continue  # panel texture / empty split cell
        if any(abs(s[0] - u[0]) < 12 * scale
               and abs(s[1] - u[1]) < 12 * scale for u in merged):
            continue  # snapped twin already covers this cell
        merged.append(s)
    return sorted(merged, key=lambda s: (s[1], s[0]))


def _navy_mask(img):
    np = _require_numpy()
    a = np.asarray(img)
    r, g, b = a[:, :, 0], a[:, :, 1], a[:, :, 2]
    # uint8-safe differences: the b>r guard makes the wrapped
    # subtraction harmless (False & anything = False).
    return ((b > 22) & (b < 115) & (b > r) & ((b - r) > 14)
            & (b > g) & ((b - g) > 8) & (r < 48))


def _slot_bg_mask_array(a):
    """Navy, dark-red OR unique-brown slot background (HxWx3).

    Reward items occasionally sit on dark red instead of navy
    (Empire's Grasp gloves, Pierre's Favours 2026-12-19, bg
    ~RGB 42,3,3): navy-only detection never produced its cells,
    so no unique candidate was even generated. Dark-red bounds
    exclude fire/candle decoration (brighter, greener)."""
    r, g, b = a[:, :, 0], a[:, :, 1], a[:, :, 2]
    navy = ((b > 22) & (b < 115) & (b > r) & ((b - r) > 14)
            & (b > g) & ((b - g) > 8) & (r < 48))
    # Strict bounds: broader red matched dark-brown scenery and
    # exploded detected slots 58 -> 334 on Pierre's screenshot.
    red = ((r >= 28) & (r < 75) & (g < 20) & (b < 20)
           & (r > g) & ((r - g) > 22)
           & (r > b) & ((r - b) > 22))
    # Unique-rarity slot background is brown/gold, not navy:
    # owned uniques in the Unique Collection tab (and unique gear
    # generally) were invisible to navy-only detection, so the
    # unique tab scanned as empty (Dimityr, 2026-12-20). Bounds
    # are strict (warm, dim, R>G>B) to keep panel wood/scenery
    # out; ghost (unowned) slots stay dimmer and are rejected
    # downstream by _ghost_dim at match level.
    unique_bg = ((r >= 42) & (r < 118) & (g >= 26) & (g < 78)
                 & (b < 48) & (r > g) & ((r - g) > 14)
                 & (g > b) & ((g - b) > 8))
    return navy | red | unique_bg


_SLOT_BG_II_CACHE: dict = {}
import threading as _threading
_SLOT_BG_LOCK = _threading.Lock()


def _slot_bg_integral(img):
    # Stash + inventory scans run in parallel on the same
    # screenshot: single-entry cache thrashed/recomputed the
    # full-frame integral. Key by image identity (holding a ref
    # so the id can't be reused), bounded to the last 2 frames.
    with _SLOT_BG_LOCK:
        hit = _SLOT_BG_II_CACHE.get(id(img))
        if hit is not None and hit[0] is img:
            return hit[1]
        np = _require_numpy()
        mask = _slot_bg_mask_array(np.asarray(img))
        ii = np.zeros((mask.shape[0] + 1, mask.shape[1] + 1),
                      dtype=np.int32)
        ii[1:, 1:] = np.cumsum(np.cumsum(
            mask, axis=0, dtype=np.int32), axis=1, dtype=np.int32)
        if len(_SLOT_BG_II_CACHE) > 2:
            _SLOT_BG_II_CACHE.clear()
        _SLOT_BG_II_CACHE[id(img)] = (img, (ii, mask.shape))
        return ii, mask.shape


def _slot_bg_fraction(img, rect) -> float:
    ii, (mh, mw) = _slot_bg_integral(img)
    x, y, w, h = rect
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(mw, x + w), min(mh, y + h)
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return float(ii[y1, x1] - ii[y0, x1]
                 - ii[y1, x0] + ii[y0, x0]) / ((x1 - x0) * (y1 - y0))


def _navy_fraction(img, rect) -> float:
    ii, (mh, mw) = _navy_integral(img)
    x, y, w, h = rect
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(mw, x + w), min(mh, y + h)
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return float(ii[y1, x1] - ii[y0, x1] - ii[y1, x0]
                 + ii[y0, x0]) / ((x1 - x0) * (y1 - y0))


def _refine_slots(img, slots, scale):
    """Snap each slot to the nearby offset with most navy interior.

    On tabs whose panel texture is bluish (Essence/Expedition) the
    navy component merges with the background and split cells land
    ~15px off the real slots; maximizing navy fraction inside the
    slot re-aligns them (Essence recognition 1 -> 7 before match
    refinement, Currency scores up across the board, tiers intact).
    Slots that still have almost no navy interior are panel-texture
    false detections and are dropped (Expedition 115 -> ~32 slots).
    Navy fractions for every offset are computed with vectorized
    integral-image indexing; the sequential improvement rule
    (update only past +0.01 / +0.005) is preserved exactly.
    """
    if not slots:
        return slots
    np = _require_numpy()
    ii, (mh, mw) = _slot_bg_integral(img)

    radius = int(round(22 * scale))
    coarse_off = np.arange(-radius, radius + 1, 3)
    fine_off = np.arange(-3, 4)
    rects = np.asarray(slots, dtype=int)
    xs, ys, ws, hs = rects[:, 0], rects[:, 1], rects[:, 2], rects[:, 3]

    def fracs_batch(bx, by, offs):
        # (n, len(offs), len(offs)) navy fractions, one integral
        # gather for every slot/offset (per-slot numpy calls and
        # Python offset loops dominated reward detect_slots).
        x0 = np.clip(bx[:, None, None] + offs[None, None, :], 0, mw)
        x1 = np.clip(bx[:, None, None] + offs[None, None, :]
                     + ws[:, None, None], 0, mw)
        y0 = np.clip(by[:, None, None] + offs[None, :, None], 0, mh)
        y1 = np.clip(by[:, None, None] + offs[None, :, None]
                     + hs[:, None, None], 0, mh)
        total = ii[y1, x1] - ii[y0, x1] - ii[y1, x0] + ii[y0, x0]
        area = np.maximum((x1 - x0) * (y1 - y0), 1)
        return np.where((x1 > x0) & (y1 > y0), total / area, 0.0)

    best_f = fracs_batch(xs, ys, np.array([0]))[:, 0, 0].copy()
    bx, by = xs.copy(), ys.copy()
    for offs, margin in ((coarse_off, 0.01), (fine_off, 0.005)):
        grid = fracs_batch(bx, by, offs)
        flat = grid.reshape(len(slots), -1)
        idx = np.argmax(flat, axis=1)
        top = flat[np.arange(len(slots)), idx]
        improve = top > best_f + margin
        if improve.any():
            dy = offs[idx // len(offs)]
            dx = offs[idx % len(offs)]
            bx = np.where(improve, bx + dx, bx)
            by = np.where(improve, by + dy, by)
            best_f = np.where(improve, top, best_f)
    out = [(int(bx[i]), int(by[i]), int(ws[i]), int(hs[i]))
           for i in range(len(slots)) if best_f[i] >= 0.06]
    uniq = []
    for s in sorted(out, key=lambda s: (s[1], s[0])):
        if not any(abs(s[0] - u[0]) < 12 * scale
                   and abs(s[1] - u[1]) < 12 * scale for u in uniq):
            uniq.append(s)
    return uniq


_NAME_CATS_CACHE: dict = {}


def _name_categories(template_meta):
    """name -> {categories}, cached (was rebuilt by scanning all
    ~1100 metas for every refined hit)."""
    key = id(template_meta)
    hit = _NAME_CATS_CACHE.get(key)
    if hit is not None and hit[0] is template_meta:
        return hit[1]
    cats: dict[str, set] = {}
    for m in template_meta or []:
        cats.setdefault(m.get("name"), set()).add(m.get("category"))
    _NAME_CATS_CACHE.clear()
    _NAME_CATS_CACHE[key] = (template_meta, cats)
    return cats



def _refine_unmatched(img, rects, names, matrix, coarse, taken,
                      allowed=None, template_meta=None,
                      coarse_step=None):
    """Offset-search alignment for unmatched occupied slots.

    Some tabs' detected slots sit ~15px off the real slot (merged
    navy background), which destroys icon matching (Essence tab:
    1/67 matched aligned-as-detected, 27+ after offset search).
    For each unmatched slot, try offsets in a +-24px grid, rank by
    coarse score (batched, exact 16x16), full-match the best offsets
    (batched across rects). Refined matches must clear
    REFINED_THRESHOLD (offset search overfits: cut skill gems
    matched runes at 0.73-0.78) and must not land on a slot already
    matched (ghost slots refining onto a real item).
    Returns {rect_index: (rect, cell_img, hit)}.
    """
    np = _require_numpy()
    if coarse is None or not rects:
        return {}
    scale = img.size[1] / _REF_H
    radius = int(round(24 * scale))
    # Finer step than the original 6*scale: Essence-tab slots land up
    # to ~12px off at half resolution and essence icons are small/
    # spiky, so coarse offsets scored 0.3-0.6 where the true offset
    # scores 0.8+ (Pierre's Essence tab, 2026-12-19). A coarser
    # 8px grid was tried for Ctrl+F speed and REJECTED: it lost
    # the compact-geometry Omen of Refreshment (true offset -2px,
    # refined score 0.814 only at exact alignment).
    step = max(2, int(round((coarse_step or 4) * scale)))
    allowed_idx = (np.arange(len(names)) if allowed is None
                   else np.asarray(list(allowed), dtype=int))
    # Per-rect template shortlist for offset ranking: ranking
    # against all ~700 single-cell templates was 0.8s of a Ctrl+F
    # (thousands of offset rows x 256 x 697). The true template
    # is in the center crop's coarse top-256 even misaligned
    # (offset search moves the same icon), and Ritual/Essence/
    # Currency templates are always included (sparse line-art
    # omens rank poorly at a misaligned center). Final acceptance
    # full-matches against every allowed template, so the
    # shortlist can only reorder offsets, never hide a label
    # whose offset ranks well under any shortlisted template.
    cats = _name_categories(template_meta)
    always = [i for i in allowed_idx
              if cats.get(names[i], set()) & {
                  "Ritual", "Essences", "Currency", "Fragments",
                  "Breach", "Delirium", "Verisium", "Abyss",
                  "Expedition", "PrecursorTablets", "Forgemarks"}]
    center_vecs = _coarse_box_vectors(img, rects)
    center_scores = center_vecs @ coarse[allowed_idx].T
    shortlists = []
    for row in center_scores:
        top = allowed_idx[np.argpartition(row, -256)[-256:]]
        shortlists.append(np.unique(np.concatenate(
            [top, np.asarray(always, dtype=int)])))

    def rank_offsets(pairs):
        """16x16 coarse score per (rect_idx, dx, dy), box-mean
        vectors via summed-area table (within ~0.02 of exact PIL
        coarse, 10x faster; final acceptance still full-matches
        exact 32x32 vectors, so ranking approximation cannot
        create a false label, only reorder candidates)."""
        cand = [(rects[i][0] + dx, rects[i][1] + dy,
                 rects[i][2], rects[i][3]) for i, dx, dy in pairs]
        vecs = _coarse_box_vectors(img, cand)
        out = np.empty(len(pairs), dtype=np.float32)
        by_rect: dict[int, list[int]] = {}
        for k, (i, _dx, _dy) in enumerate(pairs):
            by_rect.setdefault(i, []).append(k)
        for i, ks in by_rect.items():
            sub = shortlists[i]
            out[ks] = (vecs[ks] @ coarse[sub].T).max(axis=1)
        return out

    # Hierarchical ranking (Ctrl+F speed): stage 1 on a 2*step
    # grid, stage 2 expands the top stage-1 offsets by +-step.
    # The old flat step grid ranked 168 offsets/rect; this ranks
    # ~49 + <=64 and still reaches every flat-grid offset near a
    # promising peak (true offset -2px for Omen of Refreshment:
    # stage-1 winner 0 -> stage-2 -4/0 -> fine +-2 below).
    # 16x16 box-mean coarse vectors throughout (8x8 ranking
    # shifted essence-tab alignment; box-mean 16x16 tracks the
    # exact vectors within ~0.02 and tests pin recognition).
    stage1 = [(dx, dy)
              for dy in range(-radius, radius + 1, step * 2)
              for dx in range(-radius, radius + 1, step * 2)
              if (dx, dy) != (0, 0)]
    pairs = [(idx, dx, dy) for idx in range(len(rects))
             for dx, dy in stage1]
    if not pairs:
        return {}
    per_rect: dict[int, list] = {}
    for (idx, dx, dy), cs in zip(pairs, rank_offsets(pairs)):
        per_rect.setdefault(idx, []).append((float(cs), dx, dy))
    pairs2, seen2 = [], set()
    for idx, cands in per_rect.items():
        tried = {(dx, dy) for _cs, dx, dy in cands}
        for _cs, dx, dy in sorted(cands, reverse=True)[:6]:
            for fy in (-step, 0, step):
                for fx in (-step, 0, step):
                    off = (dx + fx, dy + fy)
                    if off == (0, 0) or off in tried or \
                            (idx, off) in seen2:
                        continue
                    seen2.add((idx, off))
                    pairs2.append((idx, off[0], off[1]))
    if pairs2:
        for (idx, dx, dy), cs in zip(pairs2, rank_offsets(pairs2)):
            per_rect[idx].append((float(cs), dx, dy))
    # Candidate offsets per rect: fine +-2px around the top coarse
    # candidates (thin-framed icons drop below threshold with a 2px
    # misalignment and the 4px grid can straddle the true offset),
    # pruned to the top 12 by coarse score.
    cand_cells, cand_meta = [], []  # (rect_idx, rect)
    fine = max(2, step // 2)
    # +-1 included: with step 2 the coarse grid has fixed parity
    # and +-fine expansion preserves it, so the true offset can be
    # unreachable — Pierre's Omen of Amelioration cell needed
    # dy=+2 from an odd-parity grid; aligned score 0.764, every
    # reachable offset <= 0.67 (alignment cliff, 2026-12-19).
    fine_off = sorted({-fine, -1, 0, 1, fine})
    # Expanded fine offsets per rect, pruned to top 12 by EXACT
    # coarse score, batched across rects in one vector pass.
    # (Heuristic parent-score pruning was tried for speed and
    # crowded out the true offset: Omen of Refreshment (-2,0)
    # lost to a (-4,24) family with near-equal parent scores.)
    expanded_by_rect: dict[int, list] = {}
    prune_pairs = []
    for idx, cands in per_rect.items():
        expanded, seen = [], set()
        for rank, (_cs, dx, dy) in enumerate(
                sorted(cands, reverse=True)[:6]):
            # Dense +-1 only around the top coarse candidates
            # (speed: full dense expansion tripled candidate crops).
            offs = fine_off if rank < 2 else (-fine, 0, fine)
            for fy in offs:
                for fx in offs:
                    off = (dx + fx, dy + fy)
                    if off not in seen:
                        seen.add(off)
                        expanded.append(off)
        expanded_by_rect[idx] = expanded
        prune_pairs.extend((idx, dx, dy) for dx, dy in expanded)
    if prune_pairs:
        prune_scores = rank_offsets(prune_pairs)
        scored: dict[int, list] = {}
        for (idx, dx, dy), cs in zip(prune_pairs, prune_scores):
            scored.setdefault(idx, []).append((float(cs), dx, dy))
        for idx, lst in scored.items():
            expanded_by_rect[idx] = [
                (dx, dy) for _cs, dx, dy in
                sorted(lst, reverse=True)[:12]]
    for idx, expanded in expanded_by_rect.items():
        x, y, w, h = rects[idx]
        for dx, dy in expanded:
            rect = (x + dx, y + dy, w, h)
            cand_cells.append(img.crop(
                (rect[0], rect[1], rect[0] + w, rect[1] + h)))
            cand_meta.append((idx, rect))
    hits = match_cells(cand_cells, names, matrix, coarse,
                       threshold=ESSENCE_REFINED_THRESHOLD,
                       allowed=allowed_idx)
    cats_by_name = _name_categories(template_meta)
    out = {}
    # Sequential acceptance in rect order: `taken` grows as rects
    # claim their aligned slot, exactly as before batching.
    by_rect: dict[int, list] = {}
    for (idx, rect), cell, hit in zip(cand_meta, cand_cells, hits):
        by_rect.setdefault(idx, []).append((rect, cell, hit))
    for idx in range(len(rects)):
        x, y, w, h = rects[idx]
        best = None
        for rect, cell, hit in by_rect.get(idx, []):
            cx, cy = rect[0] + w / 2, rect[1] + h / 2
            if any(abs(cx - tx) < 20 * scale and abs(cy - ty) < 20 * scale
                   for tx, ty in taken):
                continue
            if hit and hit[0].startswith("Uncut "):
                hit = None  # cut gems overfit to uncut-gem icons
            if hit and hit[1] < REFINED_THRESHOLD:
                # Only essences/tablets/currency/Ritual omens get
                # the lower refined bar: their distinctive icons
                # don't false-positive at 0.75 in tab tests, while
                # cut gems matched runes. Currency needed it live:
                # Armourer's Scrap in inventory refined to 0.788,
                # just under the 0.80 bar (Pierre, 2026-12-19).
                # Ritual omens too: sparse line-art Omen of
                # Amelioration ceilings at ~0.76 even perfectly
                # aligned (0.39 two pixels off — alignment cliff),
                # so the 0.80 refined bar made it unrecognizable
                # whenever slot detection was a few px off, which
                # is most of the time at the Favours bottom row.
                if not ("Essence" in hit[0]
                        or hit[0].endswith(" Tablet")
                        or hit[0] in _UNIQUE_TABLETS
                        or "Currency" in cats_by_name.get(hit[0], ())
                        or "Ritual" in cats_by_name.get(hit[0], ())
                        or "Forgemarks" in cats_by_name.get(hit[0], ())):
                    hit = None
            if hit and (best is None or hit[1] > best[2][1]):
                best = (rect, cell, hit)
        if best is not None:
            out[idx] = best
            taken.append((best[0][0] + w / 2, best[0][1] + h / 2))
    return out


def _near_dup(rect, tried) -> bool:
    """Rect already searched at a near-identical position AND size.

    Size matters: a 72px rect tried in one geometry must not block
    the refine search at a 60px compact-geometry rect overlapping
    it — the compact alignment is exactly what finds the item
    (Omen of Refreshment synthetic case, 2026-12-19)."""
    return any(_rect_overlap(rect, t) > 0.7
               and 0.9 < rect[2] / max(1, t[2]) < 1.11
               and 0.9 < rect[3] / max(1, t[3]) < 1.11
               for t in tried or [])


def _needs_count(name: str, unique: bool = False) -> bool:
    """Stack-count reading only for stackables: uniques, uncut gems
    and tablets don't stack and carry no count number — running
    digit/OCR count passes on them only wastes seconds (reward
    windows full of unique gear ran 4 OCR sheets + per-slot
    fallback for counts that were then forced to 1)."""
    # Regular precursor tablets stack (Abyss Tablet x10 in
    # Pierre's inventory, image-6ff3cd49); unique tablets don't.
    return not (unique or name.startswith("Uncut ")
                or name in _UNIQUE_TABLETS)


def _scan_cells(cell_imgs, names, matrix, price_lookup,
                ocr_counts: bool = True, coarse=None, progress=None,
                img=None, rects=None, template_meta=None,
                sweeps: bool = True, skip_rects=None,
                tried_rects=None, timing=None,
                reward: bool = False) -> dict:
    """Shared scan core: batch-match occupied cells, batch-OCR counts.

    progress(stage_text) is called before each stage so the panel
    always shows what it's doing (no silent >10s stage).
    Result also carries per-slot "slots" (rect, name, count, total)
    for the price-label overlay.

    Reward-window speed (Ctrl+F tries 5 geometries on one
    screenshot; profiled 2026-12-19 at ~19s on the VM, dominated
    by repeating the offset-refine / uncut-gem / unique searches
    per geometry): `skip_rects` are items already matched by an
    earlier geometry — a slot mostly inside one can't be a
    distinct item (grid items don't overlap), so it's dropped.
    `tried_rects` are unmatched slots an earlier geometry already
    ran the expensive refine/gem searches on; a near-identical
    rect (overlap > 0.7) skips those searches again (direct
    matching still runs — it's cheap and size-sensitive). The
    result's "tried_rects" lets the caller accumulate them.
    """
    _t0 = time.monotonic()
    _marks = [("start", _t0)]
    def _mark(stage):
        if timing is not None:
            now = time.monotonic()
            timing[stage] = timing.get(stage, 0.0) + now - _marks[-1][1]
            _marks.append((stage, now))
    occupied = [(c, rects[i] if rects else None)
                for i, c in enumerate(cell_imgs) if _cell_occupied(c)
                and not (skip_rects and rects and rects[i] is not None
                         and any(_rect_overlap(rects[i], s) > 0.6
                                 for s in skip_rects))]
    occupied_cells = [c for c, _r in occupied]
    if progress:
        progress(f"Matching {len(occupied_cells)} stash icons…")
    # Single cells only match 1x1 templates (stackables, jewels,
    # charms, tablets); multi-cell unique gear is matched over its
    # full footprint in the unique pass below. Without this split,
    # ~400 gear templates crowd the coarse shortlist and rare bases
    # can false-match unique art one cell at a time.
    if template_meta:
        # Reward mode (Pierre 2026-12-19): no rare-gear price
        # checks in Ctrl+F — only uniques + omens/currency/
        # stackables. Generic 1x1 matching therefore excludes
        # Unique* templates (1x1 uniques go through the
        # score+margin unique pass below, so a rare ring can't
        # floor-label as a unique accessory), and rare multi-cell
        # gear is never labeled (Ctrl+E prices rares).
        single_allowed = [i for i, m in enumerate(template_meta)
                          if m.get("w", 1) == 1 and m.get("h", 1) == 1
                          and not (reward and str(
                              m.get("category", ""))
                              .startswith("Unique"))]
    else:
        single_allowed = None
    hits = match_cells(occupied_cells, names, matrix, coarse,
                       allowed=single_allowed)
    # Forgemarks bloodvials score 0.72-0.80 even perfectly aligned
    # (dark art on navy), under the 0.75 bar -> inventory stacks
    # unlabeled (181a). Second pass restricted to Forgemarks at
    # 0.68 for unmatched cells only.
    if template_meta and any(h is None for h in hits):
        forge = [i for i in (single_allowed or range(len(names)))
                 if template_meta[i].get("category") == "Forgemarks"]
        if forge:
            retry = match_cells(occupied_cells, names, matrix, coarse,
                                threshold=0.68, allowed=forge)
            hits = [h if h is not None else r
                    for h, r in zip(hits, retry)]
    # Unmatched rects that get the expensive searches this pass.
    # Ghost-dim cells (empty navy / placeholder art, ~25% of
    # reward-window slots on a mostly-empty Favours grid) are
    # skipped: any 1x1 match there is ghost-rejected below anyway,
    # and real dim items (sparse omens bright 0.009, gems,
    # essences) clear the ghost bar. Multi-cell gear origins can
    # be ghost-dim but they go through the unique pass, not here.
    _mark("match")
    searched_rects = [occupied[i][1] for i, h in enumerate(hits)
                      if h is None and occupied[i][1] is not None
                      and not _ghost_dim(occupied[i][0])
                      and not _near_dup(occupied[i][1],
                                        tried_rects)]
    if not sweeps and coarse is not None and len(searched_rects) > 8:
        # Reward-window pruning (Ctrl+F live ~9s, 2026-12-19): a
        # Favours grid yields ~40 unmatched non-ghost rects per
        # geometry — snapped/unsnapped twins of the same cell,
        # empty navy cells offset onto borders, rare gear. The
        # refine/gem searches on all of them dominate the scan.
        # Keep, per overlapping cluster, only the rect whose coarse
        # best score is highest (the best-aligned twin), and drop
        # rects whose coarse best is hopeless (<0.38: real items
        # incl. sparse omens measure >=0.5 coarse at some twin;
        # empty/gear cells fill the 0.2-0.45 range). Pruned rects
        # are NOT added to tried_rects, so a later geometry at a
        # different scale can still search them.
        try:
            _np = _require_numpy()
            _single = single_allowed if single_allowed is not None \
                else list(range(len(names)))
            _vecs = _coarse_box_vectors(img, searched_rects) \
                if img is not None else None
            if _vecs is not None and len(_vecs):
                _best = (_vecs @ coarse[_single].T).max(axis=1)
                _order = sorted(range(len(searched_rects)),
                                key=lambda i: -float(_best[i]))
                _kept = []
                for i in _order:
                    if float(_best[i]) < 0.38:
                        continue
                    if any(_rect_overlap(searched_rects[i], k) > 0.45
                           for k in _kept):
                        continue
                    _kept.append(searched_rects[i])
                if timing is not None:
                    timing["searched_before"] = \
                        timing.get("searched_before", 0) + len(searched_rects)
                    timing["searched_after"] = \
                        timing.get("searched_after", 0) + len(_kept)
                searched_rects = _kept[:20]
        except Exception:  # noqa: BLE001 - pruning must never break scan
            pass
    searched = {id(r) for r in searched_rects}
    # Match-guided alignment refinement for unmatched slots.
    if img is not None and any(h is None for h in hits):
        scale = img.size[1] / _REF_H
        taken = [(r[0] + r[2] / 2, r[1] + r[3] / 2)
                 for (_c, r), h in zip(occupied, hits)
                 if h is not None and r is not None]
        unmatched_idx = [i for i, h in enumerate(hits)
                         if h is None and occupied[i][1] is not None
                         and id(occupied[i][1]) in searched]
        if unmatched_idx:
            if progress:
                progress(f"Aligning {len(unmatched_idx)} unmatched slots…")
            refined = _refine_unmatched(
                img, [occupied[i][1] for i in unmatched_idx],
                names, matrix, coarse, taken,
                allowed=single_allowed, template_meta=template_meta)
            for local_idx, (rect, cell, hit) in refined.items():
                i = unmatched_idx[local_idx]
                occupied[i] = (cell, rect)
                occupied_cells[i] = cell
                hits[i] = hit
    _mark("refine")
    # Uncut-gem pass over still-unmatched slots (dedicated matcher;
    # generic matching can't see past the printed level numeral).
    if img is not None and any(h is None for h in hits):
        gem_taken = [(r[0] + r[2] / 2, r[1] + r[3] / 2)
                     for (_c, r), h in zip(occupied, hits)
                     if h is not None and r is not None]
        scale = img.size[1] / _REF_H
        for i, hit in enumerate(hits):
            rect = occupied[i][1]
            if hit is not None or rect is None:
                continue
            if _near_dup(rect, tried_rects):
                continue  # earlier geometry already gem-searched it
            if _ghost_dim(occupied[i][0]):
                continue  # empty navy; real gems are never ghost-dim
            cx, cy = rect[0] + rect[2] / 2, rect[1] + rect[3] / 2
            if any(abs(cx - tx) < 20 * scale and abs(cy - ty) < 20 * scale
                   for tx, ty in gem_taken):
                continue  # ghost slot on an already-matched item
            gem = match_uncut_gem(img, rect)
            if gem is None:
                continue
            name, score, aligned = gem
            cell = img.crop((aligned[0], aligned[1],
                             aligned[0] + aligned[2],
                             aligned[1] + aligned[3]))
            occupied[i] = (cell, aligned)
            occupied_cells[i] = cell
            hits[i] = (name, score)
            gem_taken.append((aligned[0] + aligned[2] / 2,
                              aligned[1] + aligned[3] / 2))
    _mark("gem")
    # Gem tab completion: OCR the LEVEL row labels (primary level
    # source — sparse rows like Pierre's Level 14 have no glyph
    # consensus), sweep gem rows at true gem pitch (stash-pitch slot
    # splitting skips columns 3 and 8), then assign row levels from
    # labels with glyph consensus as fallback/cross-check.
    if sweeps and img is not None and any(
            h is not None and h[0].startswith("Uncut ")
            and occupied[i][1] is not None
            and occupied[i][1][0] < img.width * 0.3
            for i, h in enumerate(hits)):
        labels = gem_row_label_levels(img)
        occupied, hits = _gem_grid_sweep(img, occupied, hits, labels)
        occupied_cells = [c for c, _r in occupied]
        _apply_gem_row_levels(occupied, hits, labels, img.width,
                              img.size[1] / _REF_H)
    # Essence tab completion: sweep the essence grid at its true
    # pitch (generic stash-pitch splitting drifts and drops mostly
    # Perfect-tier essences). No-op unless >=6 essences matched in
    # the stash panel. Row inference below fills any remainder.
    # sweeps=False for reward windows: gem/essence tab layouts are
    # stash-panel-specific, and the sweep + LEVEL-label OCR would
    # otherwise rerun for every reward geometry.
    if sweeps and img is not None:
        occupied, hits = _essence_grid_sweep(
            img, occupied, hits, names, matrix, coarse, template_meta)
        occupied_cells = [c for c, _r in occupied]
    # Unique multi-cell pass: merge adjacent unmatched cells into
    # item footprints (2x1 belts, 2x2 gloves/helmets, 2x3 body/
    # weapons, 1x4 staves...) and match the union crop against
    # unique templates of exactly that footprint, at a higher bar
    # (rare bases share art with some uniques). Consumed cells are
    # excluded from matched/unmatched accounting.
    consumed: set[int] = set()
    unique_hit_idx: set[int] = set()
    unique_tried_rects: list = []
    if img is not None and template_meta and any(h is None for h in hits):
        scale = img.size[1] / _REF_H
        by_footprint: dict[tuple[int, int], list[int]] = {}
        for i, m in enumerate(template_meta):
            fp = (m.get("w", 1), m.get("h", 1))
            if fp != (1, 1) and str(m.get("category", "")).startswith("Unique"):
                by_footprint.setdefault(fp, []).append(i)
        # Pitch from median slot size (slots are pitch-sized cells).
        rects_all = [r for _c, r in occupied if r is not None]
        if rects_all and by_footprint:
            pitch_x = sorted(r[2] for r in rects_all)[len(rects_all) // 2]
            pitch_y = sorted(r[3] for r in rects_all)[len(rects_all) // 2]
            # Map cell centers to grid coords for adjacency checks.
            centers = {}
            for i, (_c, r) in enumerate(occupied):
                if r is not None:
                    centers[i] = (r[0] + r[2] / 2, r[1] + r[3] / 2)
            # Collect union-crop candidates, then score initial +
            # alignment trials batched per footprint (one matmul
            # each instead of ~50 _unique_best calls per candidate).
            raw = []  # (i, inside, rect, crop, footprint)
            _cat_by_name = {names[k]: str(m.get("category", ""))
                            for k, m in enumerate(template_meta)}
            for i, hit in enumerate(hits):
                # Reward mode: a generic 1x1 hit on a gear cell
                # (false stackable match on rare/unique art) must
                # not block the unique candidate — top-left
                # Atziri's Disdain missed live 2026-12-19 while
                # scoring 0.70+ at the true rect offline. The
                # accepted unique overrides such hits below.
                if i not in centers or (hit is not None
                                        and not reward):
                    continue
                x, y, w, h = occupied[i][1]
                for (cols, rows), idxs in by_footprint.items():
                    # Union rect: cols x rows cells from this top-left.
                    uw = int(w + (cols - 1) * pitch_x * 1.02)
                    uh = int(h + (rows - 1) * pitch_y * 1.02)
                    # Cells whose centers fall inside the union.
                    inside = [j for j, (cx, cy) in centers.items()
                              if x - 2 <= cx < x + uw + 2
                              and y - 2 <= cy < y + uh + 2]
                    # Need the footprint half covered by unmatched
                    # occupied cells, none already matched. (0.5, not
                    # 0.6: merchant-grid 2x2 uniques Silverthorne /
                    # Dreadfist had only 2 of 4 cells detected — the
                    # item background isn't navy on every cell — and
                    # were skipped despite aligned scores 0.65/0.61
                    # with wide margins, Pierre 2026-12-19.)
                    if len(inside) < cols * rows * 0.5:
                        continue
                    if any(hits[j] is not None for j in inside):
                        if not reward:
                            continue
                        # Reward: only a confident true stackable
                        # (omen/currency, score >= 0.80) inside
                        # the footprint blocks — that cell is a
                        # real neighbouring item, not gear art.
                        # Weaker/generic hits are overridden by
                        # an accepted unique (see acceptance).
                        if any(hits[j] is not None
                               and hits[j][1] >= 0.80
                               and not _cat_by_name.get(
                                   hits[j][0], "")
                               .startswith("Unique")
                               for j in inside):
                            continue
                    if reward and (_near_dup((x, y, uw, uh), tried_rects)
                                   or _slot_bg_fraction(img, (x, y, uw, uh)) < 0.18):
                        continue
                    raw.append((i, inside, (x, y, uw, uh),
                                img.crop((x, y, x + uw, y + uh)),
                                (cols, rows)))
            candidates = []
            by_fp: dict[tuple, list[int]] = {}
            for k, entry in enumerate(raw):
                by_fp.setdefault(entry[4], []).append(k)
            def _fp_work(_item):
                fp, ks = _item
                initials = _unique_best_batch24(
                    [raw[k][3] for k in ks], names, template_meta, fp)
                if not sweeps and len(ks) > 12:
                    # Dedupe near-identical union rects (snapped/
                    # unsnapped twins) keeping the BEST-initial
                    # twin, not the first: first-kept dedupe can
                    # keep a misaligned snap twin and drop the
                    # true origin (reward speed fix regression
                    # risk, Atziri miss 2026-12-19). Initials are
                    # one batched matmul, so scoring all twins
                    # first is cheap.
                    _order = sorted(
                        range(len(ks)),
                        key=lambda t: -(initials[t][1]
                                        if initials[t] else 0.0))
                    _kept_t = []
                    for t in _order:
                        if any(_rect_overlap(raw[ks[t]][2],
                                             raw[ks[u]][2]) > 0.7
                               for u in _kept_t):
                            continue
                        _kept_t.append(t)
                    ks = [ks[t] for t in _kept_t]
                    initials = [initials[t] for t in _kept_t]
                # Alignment search for promising candidates:
                # detected cells sit up to ~half a pitch off the
                # item origin on merchant/vendor grids. Same
                # score+margin acceptance bar, so rare bases
                # (best ~0.51-0.56, margin <0.03 on Pierre's
                # merchant screenshot) stay rejected.
                # Flasks (1x2, 7 templates — trials are cheap)
                # search much wider: on Pierre's Ritual Favours
                # the navy-snap put flask cells ~half a pitch
                # above the item (empty navy attracts the snap,
                # dark flask art doesn't), the misaligned initial
                # scored only 0.37, and the icon extends ~5%
                # past the navy slot into the cell border, so an
                # outset crop variant is needed too. Other
                # footprints keep the tight search (speed +
                # overfit guard).
                if reward and len(ks) > 64:
                    # Cap 24 crowded true 2x2 uniques (Bones of
                    # Ullr/Lochtonial, Ritual 1080p) out by
                    # misaligned-initial score; batched trials
                    # make 64 affordable.
                    _order = sorted(range(len(ks)), key=lambda t: -(initials[t][1] if initials[t] else 0.0))[:64]
                    ks = [ks[t] for t in _order]; initials = [initials[t] for t in _order]
                unique_tried_rects.extend(raw[k][2] for k in ks)
                gate = 0.30 if fp == (1, 2) else 0.38
                best_by_k = _unique_trial_search(
                    img, raw, ks, initials, gate, fp,
                    pitch_x, pitch_y, names, template_meta,
                    max_live=16 if reward else None)
                if fp == (1, 2) and best_by_k:
                    # Fine stage: flask score has a 1px cliff
                    # (Pierre's Blood of the Warrior: 0.538 at
                    # y=279, 0.594 at y=280 on his downscaled
                    # screenshot) — coarse steps straddle the
                    # peak. Re-search +-1 coarse step around each
                    # candidate's best rect at 1-2px granularity.
                    step_x = max(3, int(pitch_x * 0.09))
                    step_y = max(3, int(pitch_y * 0.09))
                    fine_x = max(1, step_x // 3)
                    fine_y = max(1, step_y // 3)
                    fine_crops, fine_meta = [], []
                    for k, (_best_u, rect_u, _crop) in \
                            best_by_k.items():
                        if _best_u[1] < 0.40:
                            continue  # fine gain ~0.06 max; bar 0.50
                        x, y, uw, uh = rect_u
                        for dy in range(-step_y, step_y + 1, fine_y):
                            for dx in range(-step_x, step_x + 1,
                                            fine_x):
                                if dx == 0 and dy == 0:
                                    continue
                                fine_crops.append(img.crop(
                                    (x + dx, y + dy,
                                     x + dx + uw, y + dy + uh)))
                                fine_meta.append(
                                    (k, (x + dx, y + dy, uw, uh)))
                    fine_bests = _unique_best_batch24(
                        fine_crops, names, template_meta, fp)
                    for (k, rect_u), trial, trial_best in zip(
                            fine_meta, fine_crops, fine_bests):
                        if trial_best and \
                                trial_best[1] > best_by_k[k][0][1]:
                            best_by_k[k] = (trial_best, rect_u, trial)
                # Exact 48x48 rescore of search winners: the
                # acceptance bar/margin were calibrated exact.
                if best_by_k:
                    exact = _unique_best_batch(
                        [crop for _b, _r, crop in best_by_k.values()],
                        names, template_meta, fp)
                    for (k, (_b, rect_u, crop)), best_u in zip(
                            list(best_by_k.items()), exact):
                        if best_u is not None:
                            best_by_k[k] = (best_u, rect_u, crop)
                _cell = (best_by_k[next(iter(best_by_k))][1][2] / fp[0]
                         if best_by_k else None)
                threshold, margin = _unique_bar(fp, _cell)
                for k, (best_u, rect_u, crop) in best_by_k.items():
                    # Reward navy guard: true reward items sit on
                    # navy grid cells (navy fraction >= ~0.25 on
                    # Pierre's Favours items); window decoration
                    # false-matched Mjölner 0.685/margin 0.21 at
                    # navy 0.18 once desat variants landed.
                    _navy_ok = (not reward
                                or (_slot_bg_fraction(img, rect_u) >= 0.20
                                    and rect_u[1] >= img.height * 0.10))
                    # Per-footprint bar (see _unique_bar): multi
                    # 0.60/0.14, flasks 0.50/0.28.
                    if _navy_ok and best_u[1] >= threshold and \
                            best_u[1] - best_u[2] >= margin:
                        i, inside = raw[k][0], raw[k][1]
                        candidates.append((best_u[1], i, inside, rect_u,
                                           crop, (best_u[0], best_u[1])))
                    elif (fp == (1, 2) and best_u[1] >= 0.45) or \
                            (reward and best_u[1] >= 0.55
                             and best_u[1] - best_u[2] >= 0.08):
                        # Near-miss diagnostic: a dimmed unique
                        # that still misses should be visible in
                        # the console, not silently unlabeled.
                        print(f"[stash] unique near-miss: {best_u[0]} "
                              f"fp={fp} score {best_u[1]:.3f} margin "
                              f"{best_u[1] - best_u[2]:.3f} at "
                              f"{rect_u} (bar {threshold}/{margin})")
            # Footprints independent: parallel (numpy/PIL
            # release GIL) — reward unique pass was ~5s serial.
            if len(by_fp) > 1:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(min(4, len(by_fp))) as _ex:
                    list(_ex.map(_fp_work, by_fp.items()))
            else:
                for _it in by_fp.items(): _fp_work(_it)
            # Best score first. A candidate is blocked only if its
            # origin cell was consumed or it would swallow another
            # accepted unique's origin — neighbouring items share
            # stray detected cells at their edges (Silverthorne's
            # footprint contains a cell Jarngreipr consumed, and
            # strict any-overlap rejection dropped it at 0.82).
            accepted_origins: set[int] = set()
            for _score, i, inside, rect, crop, hit_u in sorted(
                    candidates, key=lambda c: -c[0]):
                if i in accepted_origins or \
                        any(j in accepted_origins for j in inside):
                    continue
                occupied[i] = (crop, rect)
                occupied_cells[i] = crop
                hits[i] = hit_u
                unique_hit_idx.add(i)
                accepted_origins.add(i)
                if reward:
                    # Clear generic hits the unique footprint
                    # swallowed (false stackable matches on gear
                    # art) so they don't label/star.
                    for j in inside:
                        if j != i and j not in accepted_origins:
                            hits[j] = None
                consumed.update(j for j in inside
                                if j != i and j not in accepted_origins)
                print(f"[stash] unique {hit_u[0]} at {rect} "
                      f"score {hit_u[1]:.3f}")
    _mark("unique")
    # 1x1 uniques (jewels, charms, rings/amulets, relics) that the
    # generic matcher missed: same gamma+margin matcher, batched.
    if img is not None and template_meta:
        cand_idx = [i for i, hit in enumerate(hits)
                    if hit is None and i not in consumed
                    and occupied[i][1] is not None
                    and not (reward and _near_dup(occupied[i][1], tried_rects))
                    and (sweeps or not _ghost_dim(occupied[i][0]))]
        if reward:
            unique_tried_rects.extend(occupied[i][1] for i in cand_idx)
        bests = _unique_best_batch(
            [occupied[i][0] for i in cand_idx], names, template_meta,
            (1, 1))
        if reward and cand_idx:
            # 1x1 alignment search (reward only): charm/jewel art
            # can sit ~16px above its cell origin (Beira's Anguish
            # bottom-left of Pierre's Favours 2026-12-19: 0.26 at
            # the detected cell, 0.72 at dy=-18/inset 3 — a 3px
            # x-shift alone cost 0.14, so coarse + fine stages).
            # Coarse offsets batched at 24x24; fine +-6px step 2
            # with inset variants only for coarse >= 0.40; winner
            # re-scored exact 48x48, same acceptance bar below.
            _scale = img.size[1] / _REF_H
            _step = max(3, int(round(6 * _scale)))
            _fine = max(1, int(round(2 * _scale)))
            _inset = max(1, int(round(3 * _scale)))
            _trials, _meta = [], []
            _align_pos = sorted(
                (pos for pos in range(len(cand_idx))
                 if bests[pos] and 0.15 <= bests[pos][1]
                 < UNIQUE_MULTI_MATCH_THRESHOLD),
                key=lambda pos: -bests[pos][1])[:12]
            for pos in _align_pos:
                i = cand_idx[pos]
                if _slot_bg_fraction(img, occupied[i][1]) < 0.20:
                    continue
                x, y, w, h = occupied[i][1]
                for dy in range(-3 * _step, 2 * _step + 1, _step):
                    for dx in range(-2 * _step, 2 * _step + 1,
                                    _step):
                        if dx == 0 and dy == 0:
                            continue
                        _trials.append(img.crop(
                            (x + dx, y + dy, x + dx + w,
                             y + dy + h)))
                        _meta.append((pos, dx, dy))
            _coarse_best: dict = {}
            if _trials:
                for (pos, dx, dy), tb in zip(
                        _meta, _unique_best_batch24(
                            _trials, names, template_meta, (1, 1))):
                    if tb and (pos not in _coarse_best
                               or tb[1] > _coarse_best[pos][0][1]):
                        _coarse_best[pos] = (tb, dx, dy)
            _trials, _meta = [], []
            for pos, (tb, dx, dy) in _coarse_best.items():
                if tb[1] < 0.40:
                    continue
                x, y, w, h = occupied[cand_idx[pos]][1]
                for fy in range(dy - _step, dy + _step + 1, _fine):
                    for fx in range(dx - _step, dx + _step + 1,
                                    _fine):
                        for ins in (0, _inset):
                            _trials.append(img.crop(
                                (x + fx + ins, y + fy + ins,
                                 x + fx + w - ins,
                                 y + fy + h - ins)))
                            _meta.append(pos)
            if _trials:
                _fine_best: dict = {}
                for pos, crop, tb in zip(
                        _meta, _trials, _unique_best_batch24(
                            _trials, names, template_meta, (1, 1))):
                    if tb and (pos not in _fine_best
                               or tb[1] > _fine_best[pos][0][1]):
                        _fine_best[pos] = (tb, crop)
                _exact = _unique_best_batch(
                    [c for _tb, c in _fine_best.values()],
                    names, template_meta, (1, 1))
                for (pos, (_tb, _crop)), best_u in zip(
                        _fine_best.items(), _exact):
                    if best_u and (not bests[pos]
                                   or best_u[1] > bests[pos][1]):
                        bests[pos] = best_u
        for i, best_u in zip(cand_idx, bests):
            # Same reward navy guard as multi-cell: decoration
            # false-matched Levinstone 0.553 with desat variants.
            if reward and _slot_bg_fraction(
                    img, occupied[i][1]) < 0.20:
                continue
            # Reward 1x1 bar = multi bar: window buttons/decor
            # false-matched Levinstone 0.553/0.132 (desat
            # variants); stash keeps the lower calibrated bar.
            _thr = (UNIQUE_MULTI_MATCH_THRESHOLD if reward
                    else UNIQUE_MATCH_THRESHOLD)
            _mar = (UNIQUE_MULTI_MATCH_MARGIN if reward
                    else UNIQUE_MATCH_MARGIN)
            if best_u and best_u[1] >= _thr and \
                    best_u[1] - best_u[2] >= _mar:
                hit_u = (best_u[0], best_u[1])
                hits[i] = hit_u
                unique_hit_idx.add(i)
                print(f"[stash] unique {hit_u[0]} at {occupied[i][1]} "
                      f"score {hit_u[1]:.3f}")
    _mark("unique1x1")
    # Essence row inference (Pierre's insight): on the Essence tab
    # each row is one essence in 4 tier columns — Lesser / normal /
    # Greater / Perfect left to right (verified against anchors on
    # his screenshot: x=col1 Lesser, col2 normal, col3 Greater,
    # col4 Perfect in both blocks). If one slot in a row matched an
    # essence, unmatched occupied slots in that row are the same
    # essence at the tier their column implies. Guards: same row,
    # column offset within +-3 at the known pitch, inferred name
    # must exist in the icon DB, bright-pixel color must resemble
    # the anchor's (same row = same color), never override a match.
    inferred: set[int] = set()
    if img is not None:
        scale = img.size[1] / _REF_H
        pitch = _PITCH_X * scale
        tiers = ["Lesser ", "", "Greater ", "Perfect "]

        def essence_base(name: str) -> tuple[int, str] | None:
            for ti, prefix in enumerate(tiers):
                if prefix and name.startswith(prefix + "Essence of "):
                    return ti, name[len(prefix):]
            if name.startswith("Essence of "):
                return 1, name
            return None

        def bright_color(cell):
            np = _require_numpy()
            a = np.asarray(cell).astype(np.float32)
            bright = a[a.mean(axis=2) > 70]
            if len(bright) < 20:
                return None
            v = bright.mean(axis=0)
            n = float(np.linalg.norm(v))
            return v / n if n > 0 else None

        anchors = []
        for i, hit in enumerate(hits):
            if hit is None or occupied[i][1] is None:
                continue
            parsed = essence_base(hit[0])
            # Row inference is an Essence-tab layout property; in the
            # inventory (right panel) same-row essences are coincidence.
            if parsed and occupied[i][1][0] < img.width * 0.3 \
                    and not _ghost_dim(occupied[i][0], "Essence of "):
                anchors.append((i, parsed[0], parsed[1], hit))
        # Row inference is an Essence-TAB layout property: require
        # several essence anchors. A lone essence in a reward
        # window otherwise invents tier labels on neighbouring
        # currency/omen cells (synthetic geometry case, and a
        # live false-label risk on mechanic windows).
        if len(anchors) < 3:
            anchors = []
        name_set = set(names)
        for i, hit in enumerate(hits):
            rect = occupied[i][1]
            if hit is not None or rect is None \
                    or _ghost_dim(occupied[i][0], "Essence of "):
                continue
            cx, cy = rect[0] + rect[2] / 2, rect[1] + rect[3] / 2
            # Ghost slot overlapping an already-matched item: skip.
            if any(h is not None and occupied[j][1] is not None
                   and abs(cx - (occupied[j][1][0]
                                 + occupied[j][1][2] / 2)) < 20 * scale
                   and abs(cy - (occupied[j][1][1]
                                 + occupied[j][1][3] / 2)) < 20 * scale
                   for j, h in enumerate(hits)):
                continue
            for ai, a_tier, base, a_hit in anchors:
                a_rect = occupied[ai][1]
                a_cx = a_rect[0] + a_rect[2] / 2
                a_cy = a_rect[1] + a_rect[3] / 2
                if abs(cy - a_cy) > 0.3 * rect[3]:
                    continue
                offset = round((cx - a_cx) / pitch)
                if offset == 0 or abs(offset) > 3:
                    continue
                if abs((cx - a_cx) - offset * pitch) > 0.25 * pitch:
                    continue  # not on the column grid (other block)
                tier = a_tier + offset
                if not 0 <= tier < len(tiers):
                    continue
                candidate = tiers[tier] + base
                if candidate not in name_set:
                    continue
                a_col = bright_color(occupied[ai][0])
                t_col = bright_color(occupied[i][0])
                if a_col is None or t_col is None \
                        or float(a_col @ t_col) < 0.75:
                    continue
                hits[i] = (candidate, a_hit[1])
                inferred.add(i)
                print(f"[stash] essence row inference: {candidate} "
                      f"at {rect} (anchor {a_hit[0]} at {a_rect})")
                break
    # Ghost placeholder rejection: dim placeholder art in empty
    # special-tab slots template-matches its real item (Augment
    # soul cores, Essence ghosts — labels/counts for items Pierre
    # doesn't own). Reject any match whose cell is ghost-dim;
    # multi-cell uniques are checked on their union crop, which is
    # bright for real gear even when single cells are dark.
    for i, hit in enumerate(hits):
        # Multi-cell uniques exempt: placeholder art is 1x1, and a
        # genuinely dark unique union (Grip of Winter darkened in
        # game) can measure ghost-dim; score+margin already guard it.
        # 1x1 unique-pass hits are NOT exempt (Pierre 2026-12-20,
        # Expedition tab): a ghost placeholder matched an Omen via
        # the 1x1 pass (stash sweeps let ghost cells in as
        # candidates), unique_hit_idx then exempted it here, and a
        # false 7.8 chaos pill labelled an empty slot. Exemption
        # requires a rect bigger than one cell.
        _rect = occupied[i][1]
        _cell = 72 * (img.size[1] / _REF_H) if img is not None else 72
        _multi = (i in unique_hit_idx and _rect is not None
                  and (_rect[2] > 1.3 * _cell or _rect[3] > 1.3 * _cell))
        # Slot-background guard (Pierre 2026-12-21): Ritual ghost
        # slot and Augment header icon priced 7.1 chaos / 2.17 div.
        # Neither sits on a real slot background (bg fraction
        # 0.01 / 0.00-0.10 measured) while every real matched slot
        # measured >=0.16 (dim omens 0.40+, inventory 0.16+).
        # Reward windows already guard uniques at 0.20; stash/
        # inventory 1x1 matches get 0.12. Multi-cell exempt.
        # Large bright icons fill their cell, leaving little slot
        # bg: real Perfect Essence of Abrasion x20 (Pierre
        # 2026-12-21, image-0e242efb) measured bg 0.11 / bright
        # 0.32 and the 0.14 guard rejected it (Seeking/Opulence/
        # Body too). Ghosts are dim (bright ~0), so the bg guard
        # only applies to dim cells; _ghost_dim still catches
        # essence placeholders (bright 0.000).
        _bg_bad = (img is not None
                   and _rect is not None
                   and _slot_bg_fraction(img, _rect) < 0.14
                   and _cell_stats(occupied[i][0])[1] < 0.25)
        # Augment sub-tab header icons (y~125 at 1080p) match a
        # soul core at 2.17 div and are bright with bg ~0.11, so
        # neither guard above drops them. No stash grid starts
        # above 0.125*height except the Essence tab (top row
        # y145 at 1080p, exempt); inventory/reward grids sit far
        # lower. Header-band 1x1 matches are window chrome.
        _header_bad = (img is not None and _rect is not None
                       and hit is not None
                       and "Essence of " not in hit[0]
                       and _rect[1] < 0.125 * img.height)
        if hit is not None and not _multi \
                and (_bg_bad or _header_bad
                     or _ghost_dim(occupied[i][0], hit[0])):
            print(f"[stash] ghost slot rejected: {hit[0]} "
                  f"at {occupied[i][1]}")
            hits[i] = None
    matched_idx = [i for i, h in enumerate(hits)
                   if h is not None and i not in consumed]
    matched = [(occupied[i][0], hits[i], occupied[i][1])
               for i in matched_idx]
    matched_inferred = [i in inferred for i in matched_idx]
    # Occupied = real (non-ghost) cells; consumed cells belong to a
    # multi-cell unique already counted once via its union rect.
    # Counting uses a stricter ghost bar than match rejection
    # (bright < 0.05, p95 < 90): offset ghost cells carrying label
    # pixels from a previous scan shouldn't inflate the count, but
    # a matched dim item (omen) always counts.
    def _count_ghost(cell) -> bool:
        _std, bright, p95 = _cell_stats(cell)
        return bright < 0.05 and p95 < 90
    real_cells = [i for i, c in enumerate(occupied_cells)
                  if i in matched_idx or not _count_ghost(c)]
    occupied_count = len([i for i in real_cells if i not in consumed])
    unmatched = max(0, occupied_count - len(matched))
    countable = [k for k, (_cell, hit, _r) in enumerate(matched)
                 if _needs_count(hit[0],
                                 matched_idx[k] in unique_hit_idx)]
    if ocr_counts and countable:
        if progress:
            progress(f"Reading stack counts ({len(countable)} items)…")
        # Priced items, most valuable first: per-slot OCR fallback
        # order if the batched pass reads nothing.
        units = [price_lookup(matched[k][1][0]) for k in countable]
        priority = sorted((i for i, u in enumerate(units) if u),
                          key=lambda i: -units[i])
        read = ocr_stack_counts([matched[k][0] for k in countable],
                                priority=priority)
        counts = [1] * len(matched)
        for k, c in zip(countable, read):
            counts[k] = c
        print("[stash] counts: " + ", ".join(
            f"{hit[0]} x{c}" for (_cell, hit, _r), c
            in zip(matched, counts)))
    else:
        counts = [1] * len(matched)
    found: dict[str, dict] = {}
    slot_results = []
    for ((_cell, (name, score), rect), count,
         was_inferred) in zip(matched, counts, matched_inferred):
        unit = price_lookup(name)
        entry = found.setdefault(name, {"name": name, "count": 0,
                                        "unit_value": unit, "total": 0.0,
                                        "score": score})
        entry["count"] += count
        entry["score"] = min(entry["score"], score)
        total = unit * count if unit is not None else 0.0
        if unit is not None:
            entry["total"] += total
        slot_results.append({"rect": rect, "name": name, "count": count,
                             "unit_value": unit, "total": total,
                             "score": score, "inferred": was_inferred,
                             "unique": matched_idx[len(slot_results)]
                             in unique_hit_idx})
    matches = sorted(found.values(), key=lambda m: -m["total"])
    return {"matches": matches, "unmatched_cells": unmatched,
            "occupied_cells": occupied_count,
            "slots": slot_results,
            "unrecognized_rects": [r for j, ((_c, r), h)
                                   in enumerate(zip(occupied, hits))
                                   if h is None and r is not None
                                   and j not in consumed
                                   and not _count_ghost(_c)],
            "tried_rects": searched_rects + unique_tried_rects,
            "total_value": sum(m["total"] for m in matches)}


def scan_slots(img, slots, names, matrix, price_lookup,
               ocr_counts: bool = True, coarse=None, progress=None,
               template_meta=None, sweeps: bool = True,
               skip_rects=None, tried_rects=None, timing=None,
               reward: bool = False) -> dict:
    """Match detected slot rectangles; same result shape as scan_stash.

    Slot rects are clamped to the image and degenerate ones skipped —
    a bad rect must never crash the scan (PIL crop ValueError).
    """
    width, height = img.size
    cells, rects = [], []
    for x, y, w, h in slots:
        x0, y0 = max(0, int(x)), max(0, int(y))
        x1, y1 = min(width, int(x) + int(w)), min(height, int(y) + int(h))
        if x1 - x0 < 8 or y1 - y0 < 8:
            continue
        cells.append(img.crop((x0, y0, x1, y1)))
        rects.append((x0, y0, x1 - x0, y1 - y0))
    return _scan_cells(cells, names, matrix, price_lookup,
                       ocr_counts, coarse, progress, img=img, rects=rects,
                       template_meta=template_meta, sweeps=sweeps,
                       skip_rects=skip_rects, tried_rects=tried_rects,
                       timing=timing, reward=reward)


def _rect_overlap(a, b) -> float:
    """Intersection over the smaller rect's area (0..1)."""
    x0, y0 = max(a[0], b[0]), max(a[1], b[1])
    x1 = min(a[0] + a[2], b[0] + b[2])
    y1 = min(a[1] + a[3], b[1] + b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    return ((x1 - x0) * (y1 - y0)
            / max(1, min(a[2] * a[3], b[2] * b[3])))


def _drop_header_icons(matched, img_height):
    """Drop Ritual Favours header icons (coin/hourglass-lock)
    matched as items: narrow slots centred above the grid top
    (top shared by most slots) in the header band."""
    if len(matched) < 5:
        return matched
    _s = img_height / 1440.0
    _tops = sorted(s["rect"][1] for s in matched)
    _grid_top = max(_tops, key=lambda t: sum(
        1 for u in _tops if abs(u - t) <= 12 * _s))
    return [s for s in matched if not (
        s["rect"][2] <= 90 * _s and s["rect"][3] <= 180 * _s
        and s["rect"][1] + s["rect"][3] / 2 < _grid_top
        and s["rect"][1] < 0.22 * img_height)]


def scan_reward_window(img, names, matrix, price_lookup,
                       coarse=None, progress=None,
                       template_meta=None, cancel_event=None,
                       time_budget: float = 1.4) -> dict:
    """Icon-match any mechanic reward window.

    Same pipeline as the stash scan (navy slot detection, template
    matching, digit-template stack counts) over REWARD_REGION,
    tried at every REWARD_GEOMETRIES cell size so Ritual Favours,
    Expedition vendor/logbook windows, Breach/Abyss/Delirium/
    Incursion/Ultimatum/Sekhemas/Simulacrum reward grids and
    strongbox-style loot grids are all covered regardless of exact
    window position/size. Matches from different geometries that
    overlap the same icon are deduped (best score wins). Gear
    Unique rewards match over their footprint; rare gear stays
    unrecognized (base art only) — Ctrl+E prices those. Returns the scan_slots result shape;
    slots carry rects for price labels.
    """
    empty = {"matches": [], "unmatched_cells": 0, "occupied_cells": 0,
             "slots": [], "unrecognized_rects": [], "total_value": 0.0}
    matched, occupied_rects = [], []
    tried_rects: list = []
    _scan_t0 = time.monotonic()
    _no_new_streak = 0
    _huge_slots = False  # >220 slots = false-slot explosion, no window
    for gi, geometry in enumerate(REWARD_GEOMETRIES):
        # OCR short-circuit (2026-12-20 log: OCR 0.31-0.42s with
        # printed-name hits, then 2.5-5.4s of icon geometries all
        # matched=0): printed panel found, stop between geometries.
        if cancel_event is not None and cancel_event.is_set():
            print(f"[timing] reward icon pass cancelled after {gi} "
                  f"geometries (OCR printed-name hits, "
                  f"{time.monotonic() - _scan_t0:.2f}s)")
            break
        # Early stop (Ctrl+F live ~9s, 2026-12-19): geometries are
        # ordered true-Favours-first; once >=3 items are matched
        # and a whole geometry added nothing new, the window's
        # geometry is found — compact/large fallbacks only burn
        # ~1s each re-searching rare gear/empty cells. Windows
        # nothing matches yet still try every geometry.
        # Pierre 2026-12-20 log: 16.99s — geometry 0 matched 2,
        # geometry 1 added 0, geometries 2-5 burned ~12s adding
        # nothing (early-stop required >=3 matched). Two geometries
        # tried and the second added nothing = window geometry
        # found (or false matches); stop. Huge slot counts
        # (293-378 false slots on map/inventory screens) cap at
        # 2 geometries, and a hard time budget bounds the rest:
        # compact/large fallbacks only run while still fast.
        _elapsed = time.monotonic() - _scan_t0
        # >=3 matched: a stash/compact-geometry window can
        # partially match 1-2 items at Favours geometry and only
        # reveal the rest at its own geometry (test_reward_
        # window_geometries) — few matches must keep searching.
        # The 16.99s log case (matched 2) is caught by the
        # huge-slot cap below instead (293 false slots).
        if gi >= 2 and len(matched) >= 3 and _no_new_streak >= 1:
            print(f"[timing] reward early-stop after {gi} geometries "
                  f"({len(matched)} matched, {_elapsed:.2f}s)")
            break
        if gi >= 2 and _huge_slots:
            print(f"[timing] reward slot-cap stop after {gi} "
                  f"geometries ({_elapsed:.2f}s)")
            break
        if gi >= 1 and _elapsed > time_budget:
            print(f"[timing] reward time-budget stop after {gi} "
                  f"geometries ({_elapsed:.2f}s > {time_budget}s)")
            break
        _gt0 = time.monotonic()
        # Unsnapped raw grid slots included: navy snap can pull a
        # dark-art item's slot half a cell off-grid (dimmed flask),
        # leaving no candidate at the true origin — see detect_slots.
        _region = REWARD_REGION
        if img.width / img.height < 2.2:
            # 16:9 inventory starts ~w-867s, inside 0.72w: keep
            # reward matching out of the inventory columns.
            _rx = min(REWARD_REGION[2],
                      (img.width - 880 * (img.height / 1440.0))
                      / img.width)
            _region = (REWARD_REGION[0], REWARD_REGION[1], _rx,
                       REWARD_REGION[3])
        slots = detect_slots(img, _region, geometry,
                             include_unsnapped=True)
        # Snapped+unsnapped twins (~20px apart at 1080p) exploded
        # to 282 slots on Favours, crowding unique candidates out
        # of the trial cap (gloves/amulet missed live). Dedupe by
        # origin proximity within 0.37 pitch.
        _pitch = geometry[2] * img.height / 1440.0
        _dedup = []
        for _sl in slots:
            if any(abs(_sl[0] - _k[0]) <= 0.37 * _pitch
                   and abs(_sl[1] - _k[1]) <= 0.37 * _pitch
                   and _sl[2] == _k[2] for _k in _dedup):
                continue
            _dedup.append(_sl)
        if len(slots) > 220:
            _huge_slots = True
        slots = _dedup
        if len(slots) > 220:
            _huge_slots = True
        _detect_s = time.monotonic() - _gt0
        if not slots:
            print(f"[timing] geometry {geometry}: no slots "
                  f"detect={_detect_s:.2f}s")
            continue
        # Counts deferred: stack-count reading (digit templates +
        # OCR sheets) ran once per geometry — 5x the work for the
        # same merged slots. Count once below on the winners.
        # skip/tried rects stop later geometries repeating the
        # expensive searches on slots already matched or searched
        # at a near-identical rect (the Ctrl+F speed fix).
        _timing: dict = {}
        result = scan_slots(
            img, slots, names, matrix, price_lookup,
            ocr_counts=False, coarse=coarse, progress=progress,
            template_meta=template_meta, sweeps=False,
            skip_rects=[s["rect"] for s in matched],
            tried_rects=tried_rects, timing=_timing, reward=True)
        tried_rects.extend(result.get("tried_rects", []))
        _new = 0
        for slot in result["slots"]:
            dup = next((m for m in matched
                        if _rect_overlap(m["rect"], slot["rect"]) > 0.3),
                       None)
            if dup is None:
                matched.append(slot)
                _new += 1
            elif slot["score"] > dup["score"]:
                matched[matched.index(dup)] = slot
        _no_new_streak = _no_new_streak + 1 if _new == 0 else 0
        print(f"[timing] geometry {tuple(round(g * img.height / 1440.0, 1) for g in geometry)}: slots={len(slots)} "
              f"detect={_detect_s:.2f}s "
              f"scan={time.monotonic() - _gt0 - _detect_s:.2f}s "
              f"new={_new} matched={len(matched)} "
              + " ".join(f"{k}={v:.2f}s" if isinstance(v, float)
                         else f"{k}={v}"
                         for k, v in _timing.items()))
        for rect in ([s["rect"] for s in result["slots"]]
                     + result["unrecognized_rects"]):
            if not any(_rect_overlap(rect, r) > 0.3
                       for r in occupied_rects):
                occupied_rects.append(rect)
    if not occupied_rects:
        return empty
    if matched:
        # Only stackables get count reading (uniques/gems/tablets
        # are count 1 by definition — see _needs_count).
        countable = [s for s in matched
                     if _needs_count(s["name"], s.get("unique"))]
        counts = {}
        if countable:
            cells = [img.crop((s["rect"][0], s["rect"][1],
                               s["rect"][0] + s["rect"][2],
                               s["rect"][1] + s["rect"][3]))
                     for s in countable]
            units = [s["unit_value"] for s in countable]
            priority = sorted((i for i, u in enumerate(units) if u),
                              key=lambda i: -units[i])
            for slot, count in zip(
                    countable, ocr_stack_counts(cells,
                                                priority=priority)):
                counts[id(slot)] = count
        for slot in matched:
            slot["count"] = counts.get(id(slot), 1)
            slot["total"] = (slot["unit_value"] * slot["count"]
                             if slot["unit_value"] is not None else 0.0)
    # Header icons are not rewards: the Ritual Favours lock/
    # hourglass button above the grid matched as a 4.2 ex item
    # (Pierre 2026-12-21, image-41378af1). A lone 1x1 slot
    # sitting a full cell above every other slot, in the top
    # header band, is window chrome — drop it. Grid items
    # (gloves/amulet bottom-left included) share the grid top.
    matched = _drop_header_icons(matched, img.height)
    found: dict[str, dict] = {}
    for slot in matched:
        entry = found.setdefault(
            slot["name"],
            {"name": slot["name"], "count": 0,
             "unit_value": slot["unit_value"], "total": 0.0,
             "score": slot["score"]})
        entry["count"] += slot["count"]
        entry["total"] += slot["total"]
        entry["score"] = min(entry["score"], slot["score"])
    matches = sorted(found.values(), key=lambda m: -m["total"])
    unrecognized = [r for r in occupied_rects
                    if not any(_rect_overlap(r, s["rect"]) > 0.3
                               for s in matched)]
    return {"matches": matches,
            "unmatched_cells": len(unrecognized),
            "occupied_cells": len(occupied_rects),
            "slots": matched,
            "unrecognized_rects": unrecognized,
            "total_value": sum(m["total"] for m in matches)}


# --------------------------------------------------------------------------
# Full scan
# --------------------------------------------------------------------------

def scan_stash(img, grid: dict, names: list[str], matrix,
               price_lookup, ocr_counts: bool = True, coarse=None,
               progress=None, template_meta=None) -> dict:
    """Match every occupied cell in grid; price via price_lookup(name).

    Returns {matches: [{name,count,unit_value,total,score}] sorted by
    total desc (aggregated per item), unmatched_cells, occupied_cells,
    total_value}. price_lookup returns divine value or None.
    """
    cell = int(grid["cell_size"])
    cells, rects = [], []
    if cell >= 8:
        for r in range(int(grid["rows"])):
            for c in range(int(grid["cols"])):
                x = int(grid["x"]) + c * cell
                y = int(grid["y"]) + r * cell
                if x < 0 or y < 0 or x + cell > img.width or y + cell > img.height:
                    continue
                cells.append(img.crop((x, y, x + cell, y + cell)))
                rects.append((x, y, cell, cell))
    return _scan_cells(cells, names, matrix, price_lookup,
                       ocr_counts, coarse, progress, img=img,
                       rects=rects, template_meta=template_meta)

# --------------------------------------------------------------------------
# Inventory grid (fixed 12x5, right panel)
# --------------------------------------------------------------------------
# Navy-component slot detection drifts in the inventory: merged
# components split at the wrong origin and the navy snap wanders up
# to a third of a cell, so currency on the right/bottom rows missed
# (Chaos/Scrap/Alchemy/Regal/Gemcutter/Vaal/Etcher, Pierre
# 2026-12-19) while centered essences matched. The inventory grid
# is fixed: 12x5 cells, pitch ~70.5px at 1440p, right edge ~21px
# from the screen edge, top at ~786px (measured on his 3440x1440
# screenshot, half-res copy 1939x811). Anchor to that, with a small
# origin/pitch search scored by navy inside cells vs on grid lines,
# and fall back to generic detection if the panel isn't there.


def _inventory_origin_offset(img, x0, y0, pitch, scale):
    """Grid-line alignment offset (dx, dy) for the fixed anchor.

    Pierre image-6ff3cd49 (2026-12-20): Armourer's Scrap x20 /
    Abyss Tablet x10 in inventory got no pill — the fixed anchor
    sat ~5px off the true grid, dark icons scored 0.50-0.63
    direct and refine missed them; at the true origin scrap
    scores 0.88. Navy-content origin search drifts toward the
    occupied cluster, but grid LINES are panel-fixed: score each
    offset by capped-brightness profile peaks on the 12 vertical
    + 6 horizontal grid lines vs 7px either side. Only a
    confident peak (score > 20; Pierre's shots 32-35, synthetic
    no-line panel 11) moves the anchor, +-14px at 1440p max.
    """
    try:
        np = _require_numpy()
        width, height = img.size
        cap = 80.0
        gray = np.minimum(
            np.asarray(img.convert("L")).astype(np.float32), cap)
        margin = int(round(30 * scale))
        reach = int(round(14 * scale))
        side = max(2, int(round(7 * scale)))
        gx, gy = int(round(x0)), int(round(y0))
        col = gray[max(0, gy - reach):gy + int(5 * pitch) + reach,
                   gx - margin:width].mean(axis=0)
        row = gray[gy - margin:gy + int(5 * pitch) + margin,
                   max(0, gx - reach):gx + int(12 * pitch) + reach
                   ].mean(axis=1)

        def prof(profile, count, off):
            idx = [int(round(margin + i * pitch + off))
                   for i in range(count)]
            if idx[0] < 0 or idx[-1] >= len(profile):
                return None
            return float(profile[idx].mean())

        best = (0.0, 0, 0)
        for dy in range(-reach, reach + 1):
            ry = prof(row, 6, dy)
            if ry is None:
                continue
            ry -= 0.5 * (prof(row, 6, dy - side)
                         + prof(row, 6, dy + side))
            for dx in range(-reach, reach + 1):
                cx = prof(col, 12, dx)
                if cx is None:
                    continue
                cx -= 0.5 * (prof(col, 12, dx - side)
                             + prof(col, 12, dx + side))
                if cx + ry > best[0]:
                    best = (cx + ry, dx, dy)
        return best[1], best[2], best[0]
    except Exception:  # noqa: BLE001 - anchor fallback always works
        return 0, 0, 0.0


def detect_inventory_slots(img) -> list[tuple[int, int, int, int]]:
    """Exact 12x5 inventory cell rects, or [] if panel not found."""
    width, height = img.size
    scale = height / _REF_H
    ii, _shape = _navy_integral(img)

    def rect_sum(x0, y0, x1, y1):
        x0, y0 = max(0, int(x0)), max(0, int(y0))
        x1, y1 = min(width, int(x1)), min(height, int(y1))
        if x1 <= x0 or y1 <= y0:
            return 0
        return int(ii[y1, x1] - ii[y0, x1] - ii[y1, x0] + ii[y0, x0])

    # Fixed anchor (measured): origin search scored by navy content
    # drifts toward the occupied cluster (+14,-7px on Pierre's
    # screenshot), which refine rescued for currency but broke
    # multi-cell unique union crops. Trust the anchor; the generic
    # fallback in scan_inventory covers different UI scales.
    pitch = 70.5 * scale
    x0 = width - 21 * scale - 12 * pitch
    y0 = 786 * scale
    inset = pitch * 0.18
    inside = sum(rect_sum(x0 + c * pitch + inset, y0 + r * pitch + inset,
                          x0 + (c + 1) * pitch - inset,
                          y0 + (r + 1) * pitch - inset)
                 for r in range(5) for c in range(12))
    frac = inside / ((pitch - 2 * inset) ** 2 * 60)
    dx, dy, line_score = _inventory_origin_offset(
        img, x0, y0, pitch, scale)
    # Panel presence: confident grid lines ONLY. Navy frac alone
    # false-positives on dark-blue world scenery (video c7b7
    # 2026-12-20: Runeshape book in a navy map, inventory closed,
    # frac 0.62, line_score ~4 -> false "Inventory: 7.78 div"
    # pill and the printed Fenumus rows never priced). Real
    # panels score 29-37 (sparse image-6ff3cd49: 32-35); world
    # scenery ~4. frac kept for diagnostics/future tuning.
    # Line score scales with resolution (thinner lines at 1080p:
    # Pierre 1920x1080 real panel 19.5 vs 29-37 at 1440p, scenery
    # ~4 at 1440p). Fixed 20 rejected 1080p -> generic fallback
    # misaligned and missed Gemcutter's Prism (2026-12-21).
    if line_score <= 20.0 * scale:
        return []  # inventory panel not open
    if dx or dy:
        print(f"[stash] inventory grid aligned offset ({dx},{dy})")
    return [(int(x0 + dx + c * pitch), int(y0 + dy + r * pitch),
             int(pitch), int(pitch))
            for r in range(5) for c in range(12)]


def scan_inventory(img, names, matrix, price_lookup, coarse=None,
                   progress=None, template_meta=None) -> dict | None:
    """Scan the inventory grid; fixed 12x5 cells, generic fallback."""
    slots = detect_inventory_slots(img)
    if slots:
        result = scan_slots(img, slots, names, matrix, price_lookup,
                            coarse=coarse, progress=progress,
                            template_meta=template_meta)
        if result["occupied_cells"] >= 3:
            return result
    slots = detect_slots(img, INVENTORY_REGION, INVENTORY_GEOMETRY)
    if not slots:
        return None
    return scan_slots(img, slots, names, matrix, price_lookup,
                      coarse=coarse, progress=progress,
                      template_meta=template_meta)

