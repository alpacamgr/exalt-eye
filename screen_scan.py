"""One-shot screen scan: screenshot -> OCR -> match item names -> prices.

Pierre's request: press Ctrl+F once, scan what's on screen, price-check
everything found. No constant screenshots, no background OCR loop — one
screenshot per keypress, taken only when he asks.

HONEST LIMITATION: OCR reads visible TEXT only, so this pass finds
items where names are written on screen — trade window, item
tooltips, currency-exchange listings. Reward windows (Ritual
Favours, Expedition) show bare icons with names only on hover;
Ctrl+F covers those with a second pass on the same screenshot:
stash_scan.scan_reward_window icon-matches the reward grid and the
overlay draws price labels on the icons (best pick starred).

Pipeline (Linux alpha):
1. One screenshot of the primary monitor via platform_linux:
   mss (X11) -> Pillow ImageGrab (X11) -> grim/gnome-screenshot/
   spectacle when installed (Wayland compositors block silent
   capture; an X11 session is the supported setup).
2. OCR — Tesseract via pytesseract (distro `tesseract` binary +
   pip wrapper). Clear install error if either is missing.
3. match_lines() — fuzzy-match OCR lines against known poe.ninja item
   names: exact substring first (longest name wins), then difflib
   SequenceMatcher >= threshold for OCR misreads. Pure function, unit
   tested in tests/test_scan_match.py.
"""
from __future__ import annotations

import re
from difflib import SequenceMatcher

# Cap for the upscaled left-panel retry crop (keeps Tesseract fast).
OCR_MAX_SIDE = 2400
TILE_OVERLAP = 128
OCR_TIMEOUT_SECONDS = 15

from platform_linux import ScanUnavailable, capture_screen, \
    ocr_image_boxes  # noqa: E402,F401  (re-exported for callers/tests)


# --------------------------------------------------------------------------
# Text matching (pure logic — no screenshot/OCR, unit-testable anywhere)
# --------------------------------------------------------------------------

_COUNT_RE = re.compile(
    r"(?:^|[^a-z0-9])(?:x\s*(\d{1,4})|(\d{1,4})\s*x)(?![a-z0-9])", re.I)
_NON_WORD_RE = re.compile(r"[^a-z0-9 ]+")


_APOSTROPHE_RE = re.compile(r"['’‘`´ʼʹ′]")


def _normalize(text: str) -> str:
    """Lowercase, drop punctuation/apostrophes, collapse spaces.

    Apostrophes matter: poe.ninja slug names lose them ("Tecrods Gaze")
    while OCR reads the real in-game text ("Tecrod's Gaze"). OCR
    also returns curly/backtick variants ("Jeweller`s Orb",
    image-a796ad50 Greater Jeweller's Orb row missing its pill) —
    every apostrophe-like glyph joins the word instead of splitting
    it into "jeweller s".
    """
    text = _APOSTROPHE_RE.sub("", text.lower())
    text = _NON_WORD_RE.sub(" ", text)
    return " ".join(text.split())


def _possessive_alias(name: str) -> str:
    """Normalized name with possessive 's removed, or '' if none.

    OCR often splits/drops the possessive ("Greater Jeweller ’s
    Orb", "Greater Jeweller Orb"); the index name normalizes to
    "greater jewellers orb", which is not a substring of either.
    The alias "greater jeweller orb" is."""
    words = []
    changed = False
    for word in name.split():
        norm = _normalize(word)
        if _APOSTROPHE_RE.search(word) and norm.endswith("s") \
                and len(norm) > 2:
            norm = norm[:-1]
            changed = True
        words.append(norm)
    return " ".join(words) if changed else ""


def build_name_index(categories: dict) -> dict:
    """{display name: divine value} from NinjaPrices.categories.

    Duplicate names (unique variants) keep the cheapest value, matching
    NinjaPrices.by_name behaviour.
    """
    index: dict[str, float] = {}
    for rows in categories.values():
        for name, value in rows:
            if name not in index or value < index[name]:
                index[name] = value
    return index


def _extract_count(line: str) -> tuple[str, int]:
    """Pull a stack count like 'x3' / '3x' out of a line (best effort)."""
    m = _COUNT_RE.search(line)
    if not m:
        return line, 1
    count = int(m.group(1) or m.group(2))
    cleaned = (line[:m.start()] + " " + line[m.end():]).strip()
    return cleaned, max(count, 1)


_MATCH_INDEX_CACHE: dict = {}


def _normalized_name_index(name_index: dict):
    """(norm_names, by_first_word), cached per name_index object.

    The overlay reuses one name index per poe.ninja fetch; rebuilding
    the normalized structures cost a full pass over ~1100 names on
    every Ctrl+F. Cache holds a reference to the source dict so its
    id can't be reused by a different index while cached."""
    hit = _MATCH_INDEX_CACHE.get(id(name_index))
    if hit is not None and hit[0] is name_index:
        return hit[1], hit[2]
    # Pre-normalize names once; skip names too short to match safely.
    norm_names = []
    for name, value in name_index.items():
        norm = _normalize(name)
        if len(norm) >= 4:
            norm_names.append((norm, name, value))
            alias = _possessive_alias(name)
            if alias and alias != norm and len(alias) >= 4:
                norm_names.append((alias, name, value))
    # Longest first so "Greater Exalted Orb" beats "Exalted Orb" when
    # both are substrings of the same line.
    norm_names.sort(key=lambda t: -len(t[0]))
    # First-word index: a substring hit's first word must appear in the
    # line, so per line we only test a handful of candidates instead of
    # every known item (557+ names x every OCR line was ~2ms/line).
    by_first_word: dict[str, list] = {}
    for entry in norm_names:
        by_first_word.setdefault(entry[0].split(" ", 1)[0], []).append(entry)
    _MATCH_INDEX_CACHE.clear()
    _MATCH_INDEX_CACHE[id(name_index)] = (name_index, norm_names,
                                          by_first_word)
    return norm_names, by_first_word


def group_ocr_boxes(boxes: list[tuple]) -> list[tuple]:
    """Group per-word OCR boxes into text lines [(text,x,y,w,h)].

    Tesseract returns WORDS, not lines (2026-12-20 Runeshape bug:
    "1x / Perfect / Chaos / Orb" as separate words never matched the
    multi-word item name, Ctrl+F said Nothing priced found). Cluster
    by vertical centre, split on large horizontal gaps (separate UI
    panels on the same row), dedupe tile-overlap repeats."""
    words=[]
    for text,x,y,w,h in boxes or []:
        text=(text or "").strip()
        if not text: continue
        if any(text==t and abs(x-x0)<6 and abs(y-y0)<6 for t,x0,y0,_,_ in words):
            continue
        words.append((text,float(x),float(y),float(w),float(h)))
    words.sort(key=lambda b:(b[2]+b[4]/2,b[1]))
    lines=[]
    for word in words:
        text,x,y,w,h=word; cy=y+h/2
        placed=False
        for line in lines:
            ly=line[2]+line[4]/2
            if abs(cy-ly) <= max(8.0,0.6*max(h,line[4])):
                # same row: join unless a big panel gap separates them
                # BOTH sides: a far-right word processed first (slightly
                # higher cy) must not swallow a left-panel row — that
                # stretched the Runeshape Chaos rect to the inventory
                # and its pill landed top-right (2026-12-20).
                gap=max(line[1]-(x+w), x-(line[1]+line[3]))
                if gap <= max(90.0,4*max(h,line[4])):
                    line[0].append(word)
                    x0=min(line[1],x); y0=min(line[2],y)
                    line[3]=max(line[1]+line[3],x+w)-x0
                    line[4]=max(line[2]+line[4],y+h)-y0
                    line[1],line[2]=x0,y0
                    placed=True; break
        if not placed:
            lines.append([[word],x,y,w,h])
    out=[]
    for ws,x,y,w,h in lines:
        ws.sort(key=lambda b:b[1])
        out.append((" ".join(b[0] for b in ws),x,y,w,h))
    return sorted(out,key=lambda b:(b[2],b[1]))


def _same_printed_row(a: dict, b: dict) -> bool:
    """True if two same-name matches are the SAME printed row seen
    twice (tile overlap / OCR retry), not two separate rows.

    Separate rows of a printed list (Runeshape Combinations, video
    4ca617... 2026-12-20) can legitimately repeat an item — each
    row needs its own pill, so dedupe must be per-row, not per-name:
    row pitch is ~108px at 1440p, duplicate sightings land within a
    few px. No rect (plain-string lines) keeps the old per-name
    dedupe."""
    ra, rb = a.get("rect"), b.get("rect")
    if not ra or not rb:
        return True
    cy_a, cy_b = ra[1] + ra[3] / 2, rb[1] + rb[3] / 2
    cx_a, cx_b = ra[0] + ra[2] / 2, rb[0] + rb[2] / 2
    return (abs(cy_a - cy_b) <= max(24.0, ra[3], rb[3])
            and abs(cx_a - cx_b) <= 160.0)


def merge_ocr_matches(first: list, second: list) -> list[dict]:
    """Merge two OCR passes' matches (full-screen + left-panel
    retry): union by printed row, so a row dropped by one pass is
    recovered by the other and a row seen by both stays one pill
    (larger count wins). Sorted by total descending."""
    merged: list[dict] = []
    for m in list(first or []) + list(second or []):
        for i, prev in enumerate(merged):
            if prev["name"] == m["name"] and _same_printed_row(prev, m):
                if m["count"] > prev["count"]:
                    merged[i] = m
                break
        else:
            merged.append(m)
    return sorted(merged, key=lambda r: -r["total"])


def match_lines(lines: list, name_index: dict,
                threshold: float = 0.82) -> list[dict]:
    """Match OCR lines against known item names.

    Returns [{name, count, unit_value, total, rect}] sorted by total
    value descending, deduplicated per printed row (largest count
    seen wins) — identical items on separate rows each keep a match
    so every printed row gets its pill.
    """
    norm_names, by_first_word = _normalized_name_index(name_index)

    found: list[dict] = []
    for entry in lines:
        # entries may be plain strings or (text,x,y,w,h) line boxes
        raw, rect = (entry[0], tuple(entry[1:5])) if isinstance(
            entry,(tuple,list)) else (entry,None)
        if not raw or len(raw.strip()) < 4:
            continue
        cleaned, count = _extract_count(raw.strip())
        norm_line = _normalize(cleaned)
        if len(norm_line) < 4:
            continue

        hit = None  # (display_name, unit_value)
        # 1) Exact substring (word-boundary padded) — the common case for
        #    reward/trade windows where the name sits inside a longer line.
        #    Also try the line with a standalone possessive "s" token
        #    removed: OCR splits "Jeweller's" into "Jeweller ’s", which
        #    normalizes to "jeweller s" and matches neither the index
        #    name ("jewellers") nor its possessive alias ("jeweller")
        #    as a substring (image-a796ad50).
        line_variants = [norm_line]
        tokens = norm_line.split()
        if "s" in tokens:
            line_variants.append(
                " ".join(t for t in tokens if t != "s"))
        candidates = [e for w in set(tokens)
                      for e in by_first_word.get(w, ())]
        candidates.sort(key=lambda t: -len(t[0]))
        for variant in line_variants:
            padded = f" {variant} "
            for norm_name, name, value in candidates:
                if f" {norm_name} " in padded:
                    hit = (name, value)
                    break
            if hit is not None:
                break
        # 1b) Token-window fuzzy: name inside a longer grouped line
        #     with a small OCR misread ("greater jeweler orb" plus
        #     panel text) — whole-line fuzzy below can never clear
        #     the threshold once extra words dilute the ratio.
        #     Candidates share an exact first word with the line;
        #     windows are the name's token count, bar is strict.
        if hit is None and len(tokens) >= 2:
            best_ratio, best = 0.88, None
            for norm_name, name, value in candidates:
                ntok = norm_name.split()
                if len(ntok) < 2:
                    continue
                for variant in line_variants:
                    vtokens = variant.split()
                    if len(ntok) > len(vtokens):
                        continue
                    for i in range(len(vtokens) - len(ntok) + 1):
                        if vtokens[i] != ntok[0]:
                            continue
                        window = " ".join(vtokens[i:i + len(ntok)])
                        sm = SequenceMatcher(None, window, norm_name)
                        if sm.quick_ratio() < best_ratio:
                            continue
                        ratio = sm.ratio()
                        if ratio >= best_ratio:
                            best_ratio, best = ratio, (name, value)
            hit = best
        # 2) Fuzzy whole-line match for OCR misreads ("Divine 0rb").
        #    Length prune first: ratio <= 2*min/(len sum), so names far
        #    from the line length can never reach the threshold.
        if hit is None:
            best_ratio, best = threshold, None
            llen = len(norm_line)
            # OCR returns single words; fuzzy-matching one word
            # against every multi-word item name is pure waste
            # (ratio can never clear 0.82 for a 1-word line vs a
            # 2+-word name unless the word dominates the name, and
            # exact-substring above already caught real sightings).
            # Single-word lines only fuzzy-match single-word names.
            _pool = norm_names if " " in norm_line else \
                [e for e in norm_names if " " not in e[0]]
            for norm_name, name, value in _pool:
                nlen = len(norm_name)
                if 2 * min(llen, nlen) < best_ratio * (llen + nlen):
                    continue
                sm = SequenceMatcher(None, norm_line, norm_name)
                if sm.quick_ratio() < best_ratio:
                    continue
                ratio = sm.ratio()
                if ratio >= best_ratio:
                    best_ratio, best = ratio, (name, value)
            hit = best
        if hit is None:
            continue

        name, value = hit
        entry = {"name": name, "count": count,
                 "unit_value": value, "total": value * count,
                 "rect": rect}
        for i, prev in enumerate(found):
            if prev["name"] == name and _same_printed_row(prev, entry):
                if count > prev["count"]:
                    found[i] = entry
                break
        else:
            found.append(entry)
    return sorted(found, key=lambda r: -r["total"])


# --------------------------------------------------------------------------
# Screenshot + OCR live in platform_linux (mss/ImageGrab/tools +
# Tesseract); capture_screen / ocr_image_boxes / ScanUnavailable are
# imported above and re-exported so existing callers keep working.
# --------------------------------------------------------------------------

def ocr_image_line_boxes(img, lossless: bool = False) -> list[tuple]:
    """OCR -> grouped text lines [(text,x,y,w,h)] (words joined)."""
    return group_ocr_boxes(ocr_image_boxes(img, lossless=lossless))


# Left-panel OCR retry (2026-12-20, video ea91...): the full-screen
# pass intermittently drops the small Runeshape row text entirely —
# first Ctrl+F priced "1x Divine Orb", second said Nothing priced
# found, same panel. When (and only when) the first pass finds no
# printed item names, re-OCR just the left panel area, upscaled 2x
# and thresholded to black-on-white: bigger, cleaner glyphs are far
# more reliable for Tesseract than the full ultrawide frame.
# Bounded: one extra OCR of a ~1/3-width crop, hard 4s timeout, and
# the caller skips it if the first pass was already slow. It runs in
# parallel with the icon pass, so reward windows (no printed names)
# don't pay for it in wall time.
RETRY_LEFT_FRACTION = 0.32   # panel ends ~23% across at 3440 wide
RETRY_TOP_FRACTION = 0.03
RETRY_BOTTOM_FRACTION = 0.78
RETRY_TIMEOUT_SECONDS = 4.0


def left_panel_retry_image(img):
    """(enhanced_crop, origin_x, origin_y, scale) for the OCR retry.

    Crop the left panel region, upscale (2x, capped so no side
    exceeds the OCR size cap), grayscale + autocontrast +
    threshold to black text on white. Polarity follows the crop:
    a dark UI panel (light text) is inverted after thresholding so
    OCR always sees dark-on-light."""
    from PIL import Image, ImageOps
    w, h = img.size
    x1 = max(1, int(w * RETRY_LEFT_FRACTION))
    y0 = int(h * RETRY_TOP_FRACTION)
    y1 = max(y0 + 1, int(h * RETRY_BOTTOM_FRACTION))
    crop = img.crop((0, y0, x1, y1)).convert("L")
    scale = min(2.0, OCR_MAX_SIDE / max(crop.width, crop.height))
    if scale > 1.01:
        crop = crop.resize((round(crop.width * scale),
                            round(crop.height * scale)),
                           Image.LANCZOS)
    else:
        scale = 1.0
    # Otsu threshold, NOT a fixed level: the parchment panel sits at
    # gray ~100 (row strip up to ~190, text ~50), so a fixed 170
    # threshold turned the whole row into a black bar with white
    # text (verified on Pierre's screenshot). Otsu lands ~71 there:
    # panel white, "1x Divine Orb" crisp black. No autocontrast —
    # it stretches parchment texture into noise.
    hist = crop.histogram()
    total = sum(hist) or 1
    sum_all = sum(i * n for i, n in enumerate(hist))
    weight_bg = sum_bg = 0
    best_var, thresh = -1.0, 127
    for i, n in enumerate(hist):
        weight_bg += n
        if weight_bg == 0 or weight_bg == total:
            continue
        sum_bg += i * n
        mean_bg = sum_bg / weight_bg
        mean_fg = (sum_all - sum_bg) / (total - weight_bg)
        var = weight_bg * (total - weight_bg) * (mean_bg - mean_fg) ** 2
        if var > best_var:
            best_var, thresh = var, i
    crop = crop.point(lambda p, t=thresh: 255 if p > t else 0)
    # Polarity: text is the minority class. If dark pixels are the
    # majority the background is dark (dark UI panel, light text) —
    # invert so OCR always sees dark text on light background. The
    # parchment crop is ~1/3 dark (game around the panel): no invert.
    dark_fraction = sum(hist[:thresh + 1]) / total
    if dark_fraction > 0.55:
        crop = ImageOps.invert(crop)
    return crop, 0, y0, scale


def ocr_left_panel_retry_lines(img, ocr_fn=None) -> list[tuple]:
    """Retry OCR on the enhanced left-panel crop -> grouped lines
    [(text,x,y,w,h)] in ORIGINAL screenshot coordinates, so pills
    land on the panel rows exactly like first-pass hits.
    ocr_fn(crop_img) -> word boxes in crop coords (injectable for
    tests; default is the real OCR with a hard short timeout)."""
    crop, ox, oy, scale = left_panel_retry_image(img)
    if ocr_fn is None:
        boxes = ocr_image_boxes(crop, timeout=RETRY_TIMEOUT_SECONDS)
    else:
        boxes = ocr_fn(crop)
    mapped = [(text, ox + x / scale, oy + y / scale,
               bw / scale, bh / scale)
              for text, x, y, bw, bh in boxes or []]
    return group_ocr_boxes(mapped)


def ocr_image(img, lossless: bool = False) -> list[str]:
    """OCR an already-captured image. Returns grouped text lines."""
    return [text for text, *_ in ocr_image_line_boxes(img, lossless=lossless)]


def scan_screen_text() -> list[str]:
    """One screenshot + OCR (convenience wrapper)."""
    return ocr_image(capture_screen())
