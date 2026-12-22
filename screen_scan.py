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

from platform_linux import ScanUnavailable, capture_origin, \
    capture_screen, \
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
    # OCR US-spelling misread of Jeweller's (99c1/3bf4 rows kept
    # dropping): fold jeweler(s) -> jeweller(s) both sides.
    return " ".join({"jeweler": "jeweller",
                     "jewelers": "jewellers"}.get(w, w)
                    for w in text.split())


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
    """(norm_names, by_token), cached per name_index object.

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
    # Token index (any word, not just the first): OCR can misread
    # the FIRST word of a printed name ("Lessar Jeweller's Orb",
    # image-ea6cf05e Lesser row missing its pill) while the rest
    # reads clean — a first-word index then never even candidates
    # the true name for the token-window fuzzy below. Stopwords
    # excluded so "of"/"the" lines don't candidate half the index.
    by_token: dict[str, list] = {}
    for entry in norm_names:
        for tok in set(entry[0].split()):
            if len(tok) >= 3 and tok not in ("the", "and"):
                by_token.setdefault(tok, []).append(entry)
    _MATCH_INDEX_CACHE.clear()
    _MATCH_INDEX_CACHE[id(name_index)] = (name_index, norm_names,
                                          by_token)
    return norm_names, by_token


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
    # Compact printed rows pitch ~50px at 1440p (video82 lower
    # Runeshape rows); duplicate sightings land within a few px.
    # The old max(24,h) bar merged separate compact rows when the
    # OCR rect was tall, dropping a pill.
    return (abs(cy_a - cy_b) <= max(16.0, 0.5 * min(ra[3], rb[3]))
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



# --- Printed-reward dictionary matching (robust, 2026-12-20) ---
# OCR of Runeshape rows kept dropping single rows (Greater/Lesser
# Jeweller, Fenumus) while neighbours priced: exact-substring +
# SequenceMatcher windows are brittle to 1-2 glyph errors spread
# across tokens. This matcher scores EVERY dictionary name whose
# token count / edge letters could fit the line by per-token
# Levenshtein edit distance, with OCR-confusable canonicalisation,
# and accepts only low-edit, high-similarity alignments.
def _ocr_canonical(word: str) -> str:
    w = word.replace("0", "o").replace("1", "l").replace("5", "s")
    w = w.replace("rn", "m").replace("vv", "w").replace("cl", "d")
    return w


def _edit_distance(a: str, b: str, cap: int = 3) -> int:
    """Levenshtein with early cap (returns >cap when exceeded)."""
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        best = i
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[-1] + 1,
                           prev[j - 1] + (ca != cb)))
            best = min(best, cur[-1])
        if best > cap:
            return cap + 1
        prev = cur
    return prev[-1]


_PRINTED_BUCKETS_CACHE: dict = {}


def _printed_buckets(norm_names, name_index):
    hit = _PRINTED_BUCKETS_CACHE.get(id(name_index))
    if hit is not None and hit[0] is name_index:
        return hit[1]
    buckets = {}
    for entry in norm_names:
        toks = entry[0].split()
        if not toks:
            continue
        for key in ((len(toks), toks[0][0]), (len(toks), toks[-1][0])):
            buckets.setdefault(key, []).append(entry)
    _PRINTED_BUCKETS_CACHE.clear()
    _PRINTED_BUCKETS_CACHE[id(name_index)] = (name_index, buckets)
    return buckets


def _printed_dictionary_hit(line_variants, norm_names, name_index):
    """Best (name, value, score) by token edit distance, or None.

    Windows of the name's token count slide over each line variant
    (count prefixes / panel text already stripped or extra). A hit
    needs total char edits <=2 (<=3 for long names), no token off
    by >2, similarity >=0.82, and either an exact token or <=1
    total edit — unrelated lines cannot fuzzy in."""
    buckets = _printed_buckets(norm_names, name_index)
    best = None  # (edits, -len, name, value, score)
    seen = set()
    for variant in line_variants:
        vtoks = [_ocr_canonical(t) for t in variant.split()]
        if len(vtoks) < 2:
            continue
        cand = []
        for ntok in range(max(2, len(vtoks) - 2), len(vtoks) + 1):
            for edge in (vtoks[0][0], vtoks[-1][0]):
                cand += buckets.get((ntok, edge), ())
        for norm_name, name, value in cand:
            if (norm_name, variant) in seen:
                continue
            seen.add((norm_name, variant))
            ntoks = [_ocr_canonical(t) for t in norm_name.split()]
            if len(ntoks) > len(vtoks) or len(vtoks) - len(ntoks) > 2:
                continue
            cap = 3 if len(norm_name) >= 19 else 2
            for i in range(len(vtoks) - len(ntoks) + 1):
                wtoks = vtoks[i:i + len(ntoks)]
                edits = 0
                exact = 0
                ok = True
                for wt, nt in zip(wtoks, ntoks):
                    if wt == nt:
                        exact += 1
                        continue
                    d = _edit_distance(wt, nt, cap=2)
                    if d > 2:
                        ok = False
                        break
                    edits += d
                    if edits > cap:
                        ok = False
                        break
                if not ok or (exact == 0 and edits > 1):
                    continue
                sim = 1.0 - edits / max(len(norm_name), 1)
                if sim < 0.82:
                    continue
                # Coverage matters: mutated "Grater Exalted Orb"
                # (1 edit, full line) must beat exact shorter
                # "Exalted Orb" substring leaving a token over.
                key = (edits + (len(vtoks) - len(ntoks)),
                       -len(norm_name))
                if best is None or key < best[0]:
                    best = (key, name, value, sim)
    if best is None:
        return None
    return best[1], best[2], best[3]


def printed_row_geometry(matches):
    """(pitch, right_median) of a printed list, or (None, None).

    Row pitch = median gap between sorted row centres (compact
    ~54px / normal ~108px at 1440p); rights are right-aligned."""
    rows = [m for m in matches or [] if m.get("rect")]
    if len(rows) < 2:
        return None, None
    cys = sorted(m["rect"][1] + m["rect"][3] / 2 for m in rows)
    gaps = [b - a for a, b in zip(cys, cys[1:]) if b - a > 12]
    pitch = sorted(gaps)[len(gaps) // 2] if gaps else None
    rights = sorted(m["rect"][0] + m["rect"][2] for m in rows)
    return pitch, rights[len(rights) // 2]


def consensus_printed_matches(variant_matches, img_width=None):
    """OCR consensus across crop variants, clustered by row geometry.

    Each variant (threshold/gray/raw/text/full) votes per row
    cluster (centres within 24px); the name with most variant
    votes wins, ties by match score then name length. Rect is the
    median of winning sightings, count the modal count. Single-
    vote clusters far off the row pitch grid / right-alignment
    are dropped as scenery when >=4 rows establish geometry."""
    flat = []
    for vi, matches in enumerate(variant_matches or []):
        for m in matches or []:
            if m.get("rect"):
                # Printed panel is LEFT only (x<0.25w): full-screen
                # merge brought quest text "Strange Reflection"
                # in as Raven's Reflection, clustering with and
                # outvoting the Greater/Lesser Jeweller row at
                # the same y (2026-12-20). Outside rows never vote.
                if img_width and m["rect"][0] >= img_width * 0.25:
                    continue
                flat.append((vi, m))
    if not flat:
        return []
    flat.sort(key=lambda t: t[1]["rect"][1] + t[1]["rect"][3] / 2)
    clusters = []
    for vi, m in flat:
        cy = m["rect"][1] + m["rect"][3] / 2
        if clusters and abs(cy - clusters[-1][0]) <= 24:
            clusters[-1][1].append((vi, m))
            n = len(clusters[-1][1])
            clusters[-1][0] += (cy - clusters[-1][0]) / n
        else:
            clusters.append([cy, [(vi, m)]])
    winners = []
    for _cy, sightings in clusters:
        votes = {}
        for vi, m in sightings:
            v = votes.setdefault(m["name"], {"variants": set(),
                                             "score": 0.0, "ms": []})
            v["variants"].add(vi)
            v["score"] += m.get("score", 1.0)
            v["ms"].append(m)
        name, v = max(votes.items(), key=lambda kv: (
            len(kv[1]["variants"]), kv[1]["score"], len(kv[0])))
        ms = v["ms"]
        def med(vals):
            vals = sorted(vals)
            return vals[len(vals) // 2]
        rect = tuple(med([m["rect"][i] for m in ms]) for i in range(4))
        counts = [m["count"] for m in ms]
        count = max(set(counts), key=lambda c: (counts.count(c), c))
        unit = ms[0]["unit_value"]
        winners.append({"name": name, "count": count,
                        "unit_value": unit,
                        "total": (unit or 0) * count, "rect": rect,
                        "score": v["score"] / max(len(ms), 1),
                        "votes": len(v["variants"])})
    # Duplicate-row dedupe (video 471a19fa, 2026-12-21): OCR
    # variants sight the same row at two y offsets (~40px at
    # 1080p — rune-icon line vs text line), forming two
    # clusters and twin pills offset between rows. Same
    # name+count with centres within 1.8 rect-heights is one
    # row (legit adjacent duplicates sit a full pitch apart,
    # >=2.2 heights); keep more votes, tie -> lower centre
    # (the text-line sighting, pills align with the text).
    deduped = []
    for m in sorted(winners, key=lambda m: (
            m["rect"][1] + m["rect"][3] / 2)):
        cy = m["rect"][1] + m["rect"][3] / 2
        dup = next((o for o in deduped
                    if o["name"] == m["name"]
                    and o["count"] == m["count"]
                    and abs(cy - (o["rect"][1] + o["rect"][3] / 2))
                    <= 1.8 * min(o["rect"][3], m["rect"][3])), None)
        if dup is None:
            deduped.append(m)
        elif m["votes"] > dup["votes"] or (
                m["votes"] == dup["votes"] and cy > (
                    dup["rect"][1] + dup["rect"][3] / 2)):
            deduped[deduped.index(dup)] = m
    winners = deduped
    pitch, right_med = printed_row_geometry(winners)
    if pitch and len(winners) >= 4:
        kept = []
        base = min(m["rect"][1] + m["rect"][3] / 2 for m in winners)
        for m in winners:
            cy = m["rect"][1] + m["rect"][3] / 2
            off = abs((cy - base) % pitch)
            off = min(off, pitch - off)
            right = m["rect"][0] + m["rect"][2]
            nearest = min((abs(cy - (o["rect"][1] + o["rect"][3] / 2))
                           for o in winners if o is not m),
                          default=0)
            if m["votes"] == 1 and (nearest > 2.5 * pitch
                                    or abs(right - right_med) > 220
                                    or (off > 0.35 * pitch
                                        and abs(right - right_med) > 60)):
                continue  # scenery sighting, not a panel row
            kept.append(m)
        winners = kept
    return sorted(winners, key=lambda r: -r["total"])


def left_panel_matches(matches, img_width):
    """Printed matches starting in the left panel (x<0.25w) only."""
    if not img_width:
        return list(matches or [])
    return [m for m in matches or []
            if m.get("rect") and m["rect"][0] < img_width * 0.25]


def missing_printed_row_centers(matches):
    """Row centres where a printed list has a pitch gap (a row
    every OCR variant dropped: Lesser Jeweller, image-8eee1833,
    consensus 4 hits for 6 rows). Pitch = smallest row gap
    (median breaks when half the rows are missing). Cap 4."""
    rows = sorted(m["rect"][1] + m["rect"][3] / 2
                  for m in matches or [] if m.get("rect"))
    if len(rows) < 3:
        return []
    gaps = [b - a for a, b in zip(rows, rows[1:]) if b - a > 12]
    if not gaps or min(gaps) < 24:
        return []
    # Mixed-pitch panels (Runeshape image-b77f3998: tall rune
    # rows pitch ~81 at 1080p, compact rows ~60): dividing a
    # 162 gap by the MINIMUM pitch put recovery bands at +60/
    # +120 instead of the dropped Sovereign Alloy row at +81,
    # so recovery never matched. For each gap, pick the row
    # count k whose implied pitch best matches another gap.
    out = []
    for a, b in zip(rows, rows[1:]):
        gap = b - a
        others = [g for g in gaps if abs(g - gap) > 1]
        best = None
        for k in range(2, 6):
            implied = gap / k
            if implied < 24:
                continue
            err = min((abs(implied - g) / g for g in others),
                      default=0.0)
            if best is None or err < best[0]:
                best = (err, k)
        if best is None or best[0] > 0.18:
            continue
        for i in range(1, best[1]):
            if len(out) < 4:
                out.append(a + gap * i / best[1])
    return out


def match_lines(lines: list, name_index: dict,
                threshold: float = 0.82) -> list[dict]:
    """Match OCR lines against known item names.

    Returns [{name, count, unit_value, total, rect}] sorted by total
    value descending, deduplicated per printed row (largest count
    seen wins) — identical items on separate rows each keep a match
    so every printed row gets its pill.
    """
    norm_names, by_token = _normalized_name_index(name_index)

    found: list[dict] = []
    for entry in lines:
        # entries may be plain strings or (text,x,y,w,h) line boxes
        raw, rect = (entry[0], tuple(entry[1:5])) if isinstance(
            entry,(tuple,list)) else (entry,None)
        if not raw or len(raw.strip()) < 4:
            continue
        # OCR can glue a trailing possessive to the next word
        # ("Fenumus'Rune of Agony", video c7b7 rows): split
        # s'<Capital> before normalizing joins them into
        # "fenumusrune", which matches nothing.
        raw = re.sub(r"([a-z])['’‘`´ʼʹ′]([A-Z])", r"\1' \2", raw)
        cleaned, count = _extract_count(raw.strip())
        norm_line = _normalize(cleaned)
        if len(norm_line) < 4:
            continue

        hit = None  # (display_name, unit_value)
        hit_score = 1.0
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
        # Dedupe: a name sharing two tokens with the line would
        # otherwise be tested twice per pass.
        _seen = set()
        candidates = []
        for w in set(tokens):
            for e in by_token.get(w, ()):
                if id(e) not in _seen:
                    _seen.add(id(e))
                    candidates.append(e)
        candidates.sort(key=lambda t: -len(t[0]))
        dh = _printed_dictionary_hit(line_variants, norm_names,
                                     name_index)
        if dh is not None:
            hit, hit_score = (dh[0], dh[1]), dh[2]
        for variant in (line_variants if hit is None else []):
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
        #     Candidates share an exact token with the line (not
        #     necessarily the first — "Lessar Jeweller Orb" in a
        #     grouped line, image-ea6cf05e); windows are the name's
        #     token count, bar is strict, and a window must share
        #     an exact token with the name so unrelated windows
        #     can't fuzzy in.
        if hit is None and len(tokens) >= 2:
            best_ratio, best = 0.88, None
            token_set = set(tokens)
            for norm_name, name, value in candidates:
                ntok = norm_name.split()
                if len(ntok) < 2:
                    continue
                # Speed + precision prune: token-index candidates
                # sharing only one non-first token with the line
                # ("orb" alone candidates every orb) almost never
                # window-match; a real misread shares >=2 tokens
                # or its exact first token.
                if len(set(ntok) & token_set) < 2 \
                        and ntok[0] not in token_set:
                    continue
                for variant in line_variants:
                    vtokens = variant.split()
                    if len(ntok) > len(vtokens):
                        continue
                    ntok_set = set(ntok)
                    for i in range(len(vtokens) - len(ntok) + 1):
                        wtokens = vtokens[i:i + len(ntok)]
                        if not ntok_set.intersection(wtokens):
                            continue
                        window = " ".join(wtokens)
                        sm = SequenceMatcher(None, window, norm_name)
                        if sm.quick_ratio() < best_ratio:
                            continue
                        ratio = sm.ratio()
                        if ratio >= best_ratio:
                            best_ratio, best = ratio, (name, value)
            hit = best
        # 1c) Printed-reward dictionary: per-token edit distance
        # over every name that could fit (Jeweller/Fenumus rows).
        if hit is None:
            dh = _printed_dictionary_hit(line_variants, norm_names,
                                         name_index)
            if dh is not None:
                hit, hit_score = (dh[0], dh[1]), dh[2]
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
                 "rect": rect, "score": hit_score}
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


def left_panel_retry_image(img, variant="threshold"):
    """(enhanced_crop, origin_x, origin_y, scale) for the OCR retry.

    Crop the left panel region, upscale (2x, capped so no side
    exceeds the OCR limit). variant="threshold": Otsu black text
    on white (polarity follows the crop). variant="gray": plain
    autocontrast grayscale, no threshold — a second, independent
    look at the same rows, because the thresholded crop
    intermittently reads NOTHING on a static Runeshape panel
    (video 81a4f854, 2026-12-20: several Ctrl+F presses showed
    only a false stash total, then the same panel suddenly
    priced all 3 rows). Crop width is height-capped (0.62h):
    the panel ends ~0.56h, and the old 0.32w crop on ultrawide
    included ~300px of fire scenery whose bright pixels skew
    the Otsu threshold frame to frame."""
    w, h = img.size
    x1 = max(1, min(int(w * RETRY_LEFT_FRACTION), int(h * 0.62)))
    y0 = int(h * RETRY_TOP_FRACTION)
    y1 = max(y0 + 1, int(h * RETRY_BOTTOM_FRACTION))
    raw = img.crop((0, y0, x1, y1))
    if variant in ("text", "textthresh"):
        # Text-only crop: skip the rune-icon column (~0.23h) whose
        # glyphs merge into row lines and drop Jeweller rows
        # (99c1 Greater / 3bf4 Lesser still missing after full +
        # threshold/gray/raw). Names are right-aligned in
        # ~0.23-0.50h; tighter crop upscales cleaner.
        tx0 = int(h * 0.23)
        traw = img.crop((tx0, y0, x1, y1))
        if variant == "textthresh":
            crop, scale = _enhance_ocr_crop(traw)
            return crop, tx0, y0, scale
        from PIL import ImageOps
        crop = ImageOps.autocontrast(traw.convert("L"))
        scale = min(2.0, OCR_MAX_SIDE / max(crop.width, crop.height))
        if scale > 1.01:
            crop = crop.resize((round(crop.width * scale),
                                round(crop.height * scale)))
        else:
            scale = 1.0
        return crop, tx0, y0, scale
    if variant == "raw":
        # Third independent look: plain upscale, no contrast or
        # threshold processing (Jeweller rows dropped by both
        # processed variants, images 94050/07f12).
        crop = raw
        scale = min(2.0, OCR_MAX_SIDE / max(crop.width, crop.height))
        if scale > 1.01:
            crop = crop.resize((round(crop.width * scale),
                                round(crop.height * scale)))
        else:
            scale = 1.0
        return crop, 0, y0, scale
    if variant == "gray":
        from PIL import ImageOps
        crop = ImageOps.autocontrast(raw.convert("L"))
        scale = min(2.0, OCR_MAX_SIDE / max(crop.width, crop.height))
        if scale > 1.01:
            crop = crop.resize((round(crop.width * scale),
                                round(crop.height * scale)))
        else:
            scale = 1.0
        return crop, 0, y0, scale
    crop, scale = _enhance_ocr_crop(raw)
    return crop, 0, y0, scale


def ocr_left_panel_retry_lines(img, ocr_fn=None,
                               variant="threshold") -> list[tuple]:
    """Retry OCR on the enhanced left-panel crop -> grouped lines
    [(text,x,y,w,h)] in ORIGINAL screenshot coordinates, so pills
    land on the panel rows exactly like first-pass hits.
    ocr_fn(crop_img) -> word boxes in crop coords (injectable for
    tests; default is the real OCR with a hard short timeout)."""
    crop, ox, oy, scale = left_panel_retry_image(img, variant)
    if ocr_fn is None:
        boxes = ocr_image_boxes(crop, timeout=RETRY_TIMEOUT_SECONDS)
    else:
        boxes = ocr_fn(crop)
    mapped = [(text, ox + x / scale, oy + y / scale,
               bw / scale, bh / scale)
              for text, x, y, bw, bh in boxes or []]
    return group_ocr_boxes(mapped)


def ocr_missing_printed_rows(img, matches, name_index, ocr_fn=None):
    """Re-OCR pitch-gap row bands of a printed panel and return
    recovered matches. Windows OCR intermittently returns NO
    words for one row in every crop variant (Lesser/Greater
    Jeweller, images 8eee1833/99c1) while neighbours read clean;
    a tight band crop at 3x is a different OCR problem and
    reads it. Bounded: <=4 bands, left panel x<0.25w only."""
    centers = missing_printed_row_centers(matches)
    if not centers:
        return []
    pitch, _right = printed_row_geometry(matches)
    gaps = []
    rows = sorted(m["rect"][1] + m["rect"][3] / 2
                  for m in matches if m.get("rect"))
    gaps = [b - a for a, b in zip(rows, rows[1:]) if b - a > 12]
    pitch = min(gaps) if gaps else (pitch or 54)
    w, h = img.size
    x0 = int(w * 0.05); x1 = int(w * (0.32 if w / h < 2.2 else 0.25))
    found = []
    for cy in centers:
        y0 = max(0, int(cy - pitch * 0.55))
        y1 = min(h, int(cy + pitch * 0.55))
        band = img.crop((x0, y0, x1, y1))
        variants = []
        crop, scale = _enhance_ocr_crop(band)
        variants.append((crop, scale))
        # Text-only band (skip rune-icon column): Sovereign
        # Alloy row reads in no full-band variant live.
        _tx = int(h * 0.23)
        if _tx > x0:
            _tband = img.crop((_tx, y0, x1, y1))
            _tc, _ts = _enhance_ocr_crop(_tband)
            variants.append((_tc, _ts, _tx))
        variants.append((band, 1.0))
        from PIL import ImageOps
        gray = ImageOps.autocontrast(band.convert("L"))
        gs = min(3.0, OCR_MAX_SIDE / max(gray.width, gray.height))
        variants.append((gray.resize((round(gray.width * gs),
                                      round(gray.height * gs))), gs))
        for _var in variants:
            crop, scale = _var[0], _var[1]
            _vx = _var[2] if len(_var) > 2 else x0
            try:
                boxes = (ocr_fn(crop) if ocr_fn is not None
                         else ocr_image_boxes(
                             crop, timeout=RETRY_TIMEOUT_SECONDS))
            except Exception:  # noqa: BLE001 - recovery is bonus
                continue
            mapped = [(t, _vx + bx / scale, y0 + by / scale,
                       bw / scale, bh / scale)
                      for t, bx, by, bw, bh in boxes or []]
            for m in match_lines(group_ocr_boxes(mapped), name_index):
                if m.get("rect") and abs(
                        m["rect"][1] + m["rect"][3] / 2 - cy) \
                        <= 0.35 * pitch:
                    if all(m["name"] != f["name"] or abs(
                            m["rect"][1] - f["rect"][1]) > 12
                           for f in found):
                        found.append(m)
            if found and abs(found[-1]["rect"][1]
                             + found[-1]["rect"][3] / 2 - cy) \
                    <= 0.35 * pitch:
                break
    if found:
        print(f"[ocr] missing-row recovery: "
              f"{[m['name'] for m in found]}")
    return found



# Unique Collection tab (Pierre image-30eddcfb, 2026-12-20): owned
# uniques are LARGE cards with the name printed in the header band
# ("COAT OF RED"); unowned cards read "???". Icon matching sees
# neither (card art is not a slot icon, ghost art is dim), so the
# tab scanned at <0.01 ex with no pill on the one owned unique.
# Fix: OCR the stash panel crop during the stash pass and match
# printed names against UNIQUE categories only. "???" can never
# match a name, tab labels ("unique", "Trade", category %) are
# outside the crop or not unique names, and the search box (where
# a typed unique name would false-positive) is below the crop.
# Geometry measured on image-30eddcfb (1904x797 = 3440x1440 scaled):
# panel right ~0.567h, cards 3 across, card w ~0.148h, pitch
# ~0.159h, header band y ~0.358-0.389h for the first card row,
# next row headers ~0.634h, search box ~0.75h. UI scales with
# screen height, so all bounds are height fractions (width-capped
# for narrow windows). Enhanced crop verified on that screenshot:
# Otsu+invert renders "COAT OF RED" crisp black-on-white.
UNIQUE_PANEL_WIDTH_H = 0.58     # crop width (panel ~0.567h)
UNIQUE_CROP_TOP_H = 0.105       # below the tab-name row
UNIQUE_CROP_BOTTOM_H = 0.70     # above page count / search box
UNIQUE_CARD_HALF_W_H = 0.074    # half card width (name is centred)
UNIQUE_COLUMN_BOUNDS_H = (0.19, 0.35)  # gaps between card columns
# Pierre (2026-12-20, clarified image-f41ebb88): the pill sits
# TOP-RIGHT inside the card but UNDER the name header, on the
# dark card area — never over the name, never mid-card. Header
# glyph centre to pill top is ~0.020h (Coat of Red header
# centre y~314/802, dark area starts y~325, pill top ~330).
# The drawn pill is
# ~28px tall (11pt bold, fixed font in both builds) with its
# right edge at label-spec x + 4 and bottom at spec y + 1, and
# label_specs puts the spec at rect bottom-right minus 2 — so
# the anchor rect below is back-solved from the desired pill
# rect (inset from the card's top/right edges), not the card.
UNIQUE_PILL_TOP_BELOW_CY_H = 0.020
UNIQUE_PILL_INSET_PX_1440 = 8.0
UNIQUE_PILL_HEIGHT_PX = 28.0
UNIQUE_OCR_TIMEOUT_SECONDS = 4.0


def _enhance_ocr_crop(crop):
    """(enhanced, scale): upscale 2x (capped), Otsu threshold,
    polarity so OCR sees dark text on light. Shared by the
    left-panel retry and the Unique Collection crop."""
    from PIL import Image, ImageOps
    crop = crop.convert("L")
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
    return crop, scale


def unique_collection_crop_image(img):
    """(enhanced_crop, origin_x, origin_y, scale) for the stash
    panel area where Unique Collection cards print their names."""
    w, h = img.size
    x1 = max(1, min(int(w * 0.52), int(h * UNIQUE_PANEL_WIDTH_H)))
    y0 = int(h * UNIQUE_CROP_TOP_H)
    y1 = max(y0 + 1, int(h * UNIQUE_CROP_BOTTOM_H))
    crop, scale = _enhance_ocr_crop(img.crop((0, y0, x1, y1)))
    return crop, 0, y0, scale


def unique_name_index(categories: dict) -> dict:
    """{unique display name: divine value}, cheapest variant wins.
    Only Unique* categories: printed card names are uniques, and
    restricting the index keeps tab/category labels and currency
    words in the panel from ever matching."""
    index: dict[str, float] = {}
    for cat, rows in (categories or {}).items():
        if not str(cat).startswith("Unique"):
            continue
        for name, value in rows:
            if name not in index or value < index[name]:
                index[name] = value
    return index


def unique_collection_matches(img, categories, ocr_fn=None) -> list[dict]:
    """Printed owned-unique names in the stash panel -> priced
    matches [{name, count=1, unit_value, total, rect, source}].

    rect is the pill anchor rect for label_specs (bottom-right
    pinned), back-solved so the drawn pill always lands in the
    top-right corner inside the estimated card rectangle
    (name is centred on the card), inset from both edges.
    Unowned "???" cards produce no match. Word boxes are grouped
    per card column so two owned cards on one row never merge
    into one line (which would lose the second pill).
    ocr_fn(crop_img) -> word boxes in crop coords (injectable)."""
    index = unique_name_index(categories)
    if not index:
        return []
    crop, ox, oy, scale = unique_collection_crop_image(img)
    if ocr_fn is None:
        boxes = ocr_image_boxes(crop,
                                timeout=UNIQUE_OCR_TIMEOUT_SECONDS)
    else:
        boxes = ocr_fn(crop)
    h = img.height
    mapped = []
    for text, x, y, bw, bh in boxes or []:
        if not any(c.isalpha() for c in (text or "")):
            continue  # "???", "0%", page numbers: never a name
        mapped.append((text, ox + x / scale, oy + y / scale,
                       bw / scale, bh / scale))
    # Group per card column (boundaries sit in the gaps between
    # cards, so a centred name never straddles one).
    # 1080p UI cards are relatively larger (Pierre 2026-12-21
    # image-b70752b7: card 183px wide = 0.169h, pitch 0.185h,
    # vs 0.148h/0.159h at 1440p) — 1440p constants put the
    # pill ~22px left and ~15px low, not top-right under the
    # name. Native ~1080p gets its own measured constants;
    # downscaled/1440p geometry unchanged.
    _1080 = 900 <= h <= 1200
    _bounds_h = (0.207, 0.392) if _1080 else UNIQUE_COLUMN_BOUNDS_H
    bounds = [b * h for b in _bounds_h]
    columns: dict[int, list] = {}
    for box in mapped:
        cx = box[1] + box[3] / 2
        col = sum(1 for b in bounds if cx > b)
        columns.setdefault(col, []).append(box)
    lines = []
    for col_boxes in columns.values():
        lines.extend(group_ocr_boxes(col_boxes))
    panel_w = min(img.width * 0.52, h * UNIQUE_PANEL_WIDTH_H)
    out = []
    for m in match_lines(lines, index):
        rect = m.get("rect")
        if not rect:
            continue
        x, y, w, hh = rect
        if x + w > panel_w + 0.03 * h:
            continue  # outside the stash panel (tab list / game)
        if not (UNIQUE_CROP_TOP_H * h - 4 <= y
                and y + hh <= UNIQUE_CROP_BOTTOM_H * h + 4):
            continue
        cx, cy = x + w / 2, y + hh / 2
        card_right = cx + (0.090 if _1080
                           else UNIQUE_CARD_HALF_W_H) * h
        inset = UNIQUE_PILL_INSET_PX_1440 * (h / 1440)
        # Desired drawn pill: top-right inside the card, UNDER
        # the name header on the dark area (image-f41ebb88).
        # At 1080p the header band bottom is ~0.015h below the
        # glyph centre and the drawn pill is ~21px tall
        # (font scales with height), not 28.
        pill_right = card_right - inset
        pill_bottom = (cy + (0.015 if _1080
                             else UNIQUE_PILL_TOP_BELOW_CY_H) * h
                       + inset + (UNIQUE_PILL_HEIGHT_PX * h / 1440
                                  if _1080
                                  else UNIQUE_PILL_HEIGHT_PX))
        # label_specs spec = rect bottom-right - 2; drawn pill
        # right = spec x + 4, bottom = spec y + 1 (both builds).
        rect_right = pill_right - 2
        rect_bottom = pill_bottom + 1
        out.append({**m, "count": 1, "total": m["unit_value"],
                    "source": "printed-unique",
                    "rect": (x, y, max(1.0, rect_right - x),
                             max(1.0, rect_bottom - y))})
    return sorted(out, key=lambda m: -m["total"])


def merge_printed_unique_matches(result, printed):
    """Fold printed Unique Collection matches into a stash-scan
    result (or create one when icon detection found no slots).
    A name the icon pass already priced keeps one pill/total,
    but its rect is replaced by the printed anchor. Pure."""
    if not printed:
        return result
    if result is None:
        result = {"matches": [], "slots": [],
                  "unrecognized_rects": [], "occupied_cells": 0,
                  "unmatched_cells": 0, "total_value": 0.0}
    # Icon pass may have matched the card's centre art (Beira's
    # Anguish, image-61e17a9c: pill mid-card). The printed-name
    # anchor (top-right under header) always wins the rect; the
    # icon slot keeps its count/total, no double pill/total.
    icon_slots: dict[str, list] = {}
    for slot in result.get("slots", []):
        icon_slots.setdefault(
            str(slot.get("name", "")).lower(), []).append(slot)
    for m in printed:
        twins = icon_slots.get(m["name"].lower())
        if twins:
            twins.pop(0)["rect"] = m["rect"]
            continue
        result.setdefault("slots", []).append(
            {"name": m["name"], "count": 1,
             "unit_value": m["unit_value"], "total": m["total"],
             "rect": m["rect"]})
        for prev in result["matches"]:
            if prev["name"] == m["name"]:
                prev["count"] += 1
                prev["total"] += m["total"]
                break
        else:
            result["matches"].append(
                {"name": m["name"], "count": 1,
                 "unit_value": m["unit_value"], "total": m["total"]})
        result["total_value"] = result.get("total_value", 0.0) \
            + m["total"]
        result["occupied_cells"] = result.get("occupied_cells", 0) + 1
    result["matches"].sort(key=lambda m: -m["total"])
    return result


def ocr_image(img, lossless: bool = False) -> list[str]:
    """OCR an already-captured image. Returns grouped text lines."""
    return [text for text, *_ in ocr_image_line_boxes(img, lossless=lossless)]


def scan_screen_text() -> list[str]:
    """One screenshot + OCR (convenience wrapper)."""
    return ocr_image(capture_screen())
