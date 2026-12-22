"""Price data sources: poe.ninja (aggregated) + official trade API (live).

Verified live 2026-12-19 from the build VM:
- poe.ninja PoE2 economy endpoints return JSON for league
  "Conquerors of Wraeclast". Exchange overviews give primaryValue in Divine
  Orbs and core.rates {exalted: 300, chaos: 21.35} (units per Divine).
  Stash item overviews give uniques with primaryValue in Divine.
- pathofexile.com/api/trade2 data + search endpoints answer WITHOUT a
  POESESSID cookie (HTTP 200), with X-Rate-Limit-* headers. A cookie is
  still supported via config in case Cloudflare starts challenging.

Only stdlib urllib is used, so the app has no HTTP dependency.
"""
from __future__ import annotations

import http.client
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from statistics import median

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36 "
              "PoE2PriceOverlay/1.0 (personal price-check tool)")

CACHE_DIR = Path(__file__).parent / "cache"


class RateLimited(Exception):
    def __init__(self, retry_after: float):
        self.retry_after = retry_after
        super().__init__(f"Rate limited, retry in {retry_after:.0f}s")


class TradeUnavailable(Exception):
    pass


def _http_json(url: str, body: dict | None = None, cookie: str = "",
               timeout: float = 30,
               etag: str = "") -> tuple[dict | None, dict]:
    """GET (or POST if body) JSON. Returns (data, response headers);
    data is None on HTTP 304 (ETag unchanged — poe.ninja responses
    are HTTP-cached ~5 min, ETag-based; docs at poe.ninja/docs/api)."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = f"POESESSID={cookie}"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8")), dict(resp.headers)
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None, dict(e.headers)
        if e.code == 429:
            retry = float(e.headers.get("Retry-After", "60") or 60)
            raise RateLimited(retry) from e
        text = f"HTTP {e.code} from {urllib.parse.urlparse(url).netloc}"
        try:
            message = json.loads(e.read().decode("utf-8"))["error"]["message"]
            text += f": {str(message)[:200]}"
        except Exception:  # noqa: BLE001 - the body is only extra detail
            pass
        raise TradeUnavailable(text) from e
    except (OSError, json.JSONDecodeError, http.client.HTTPException) as e:
        raise TradeUnavailable(str(e)) from e


# --------------------------------------------------------------------------
# poe.ninja aggregated prices
# --------------------------------------------------------------------------

# Exchange categories verified to return lines for the current league.
EXCHANGE_CATEGORIES = [
    "Currency", "Fragments", "Runes", "Essences", "Expedition", "Ritual",
    "UncutGems", "SoulCores", "Idols", "Breach", "Delirium", "Abyss",
    # Verisium/alloys/crests/starlit ore (Expedition tab contents;
    # verified live 2026-12-19: 24 priced items with icons). The
    # Expedition category itself only prices flux + logbooks.
    "Verisium",
    # Conquerors of Wraeclast league resources (verified live
    # 2026-12-20: 17 priced items with icons — Sanguar
    # Resin/Thread/Oil, Crimson/Scarlet/Vermilion tiers,
    # Bloodvials, Raw Bloodstone). Pierre's inventory stacks
    # were unlabeled and Ctrl+E showed no price without it.
    "Forgemarks",
]
UNIQUE_CATEGORIES = [
    "UniqueWeapons", "UniqueArmours", "UniqueAccessories",
    "UniqueFlasks", "UniqueJewels", "UniqueCharms",
    "UniqueSanctumRelics",
    # Tablets are priced in the stash overviews (verified live
    # 2026-12-19): UniqueTablets = 9 unique tablets by name;
    # PrecursorTablets = regular tablet bases by type (variants
    # collapsed to cheapest by the unique-price logic below).
    "UniqueTablets", "PrecursorTablets",
]


@dataclass
class NinjaPrices:
    league: str
    rates: dict = field(default_factory=dict)      # currency -> units per Divine
    by_name: dict = field(default_factory=dict)    # lower name -> (divine value, category)
    categories: dict = field(default_factory=dict) # category -> [(name, divine value)]
    fetched_at: float = 0.0

    def lookup(self, name: str) -> float | None:
        hit = self.by_name.get(name.strip().lower())
        return hit[0] if hit else None

    def to_exalted(self, divine: float) -> float:
        return divine * self.rates.get("exalted", 0) if self.rates.get("exalted") else 0.0


# poe.ninja PoE2 economy data refreshes roughly hourly upstream and
# responses are HTTP-cached ~5 minutes (ETag) — polling faster than
# 5 min only re-downloads identical data (poe.ninja/docs/api).
# TTL is therefore capped at 300s; ETag revalidation makes a
# refresh that finds no change nearly free (304, no body).
MAX_TTL_SECONDS = 300
MIN_MANUAL_REFRESH_SECONDS = 30
# Background ETag revalidation cadence. poe.ninja responses are
# CDN-cached (observed Cache-Control max-age=600, Age header,
# ETag; docs: ~5 min HTTP cache, PoE2 data ~hourly upstream),
# so conditional requests are cheap 304s until the cache rolls
# — revalidating every 2 min catches the hourly update within
# ~2 min without hammering origin. A 429 sets a backoff from
# Retry-After and pauses all refresh until it expires.
BACKGROUND_REVALIDATE_SECONDS = 120


def price_age_text(fetched_at: float, now: float | None = None) -> str:
    """'just now' / '3 min old' / '1.2 h old' for panel footers."""
    if not fetched_at:
        return "not fetched yet"
    age = max(0.0, (now or time.time()) - fetched_at)
    if age < 45:
        return "just now"
    if age < 120:
        return f"{age:.0f}s old"
    if age < 3600:
        return f"{age / 60:.0f} min old"
    return f"{age / 3600:.1f} h old"


class NinjaClient:
    def __init__(self, league: str, ttl_seconds: int = 300):
        self.league = league
        # Cap: an old config's 900 becomes 300 (see above); a
        # smaller explicit value is honored.
        self.ttl = max(30, min(int(ttl_seconds), MAX_TTL_SECONDS))
        self._cache: NinjaPrices | None = None
        self._lock = threading.Lock()
        self._refreshing = False
        self._etags: dict = {}       # (kind, cat) -> ETag
        self._raw: dict = {}         # (kind, cat) -> last JSON body
        self._last_manual_refresh = 0.0
        self._last_checked_at = 0.0  # last ETag revalidation
        self._backoff_until = 0.0    # 429 Retry-After horizon
        self._bg_started = False

    @property
    def fetched_at(self) -> float:
        return self._cache.fetched_at if self._cache else 0.0

    @property
    def last_checked_at(self) -> float:
        return self._last_checked_at

    def start_background_refresh(self) -> None:
        """Daemon thread: ETag-revalidate every
        BACKGROUND_REVALIDATE_SECONDS once prices exist, so the
        hourly poe.ninja update lands within ~2 min even if
        Pierre doesn't scan/press Ctrl+Shift+R. Scans still
        serve stale-while-revalidate; 429 backoff pauses it."""
        with self._lock:
            if self._bg_started:
                return
            self._bg_started = True
        def run():
            while True:
                time.sleep(15)
                try:
                    if not self._cache:
                        continue
                    now = time.time()
                    if now < self._backoff_until:
                        continue
                    due = max(self._last_checked_at,
                              self._cache.fetched_at) + \
                        BACKGROUND_REVALIDATE_SECONDS
                    if now >= due:
                        self._refresh_in_background()
                except Exception:  # noqa: BLE001 - keep thread alive
                    pass
        threading.Thread(target=run, daemon=True).start()

    def age_text(self) -> str:
        return price_age_text(self.fetched_at)

    def refresh(self) -> tuple[NinjaPrices, bool]:
        """Manual refresh (hotkey). Returns (prices, did_fetch).
        Guarded to once per MIN_MANUAL_REFRESH_SECONDS so mashing
        the key can't hammer poe.ninja; ETags make the fetch cheap
        when nothing changed upstream."""
        now = time.time()
        if self._cache and now - self._last_manual_refresh < \
                MIN_MANUAL_REFRESH_SECONDS:
            return self._cache, False
        self._last_manual_refresh = now
        return self.prices(force=True), True

    def _overview(self, kind: str, category: str) -> dict:
        q = urllib.parse.urlencode({"league": self.league, "type": category})
        if kind == "stash":
            url = f"https://poe.ninja/poe2/api/economy/stash/current/item/overview?{q}"
        else:
            url = f"https://poe.ninja/poe2/api/economy/exchange/current/overview?{q}"
        # 10s cap: 17 categories are fetched in parallel, so a hung
        # connection must not stall a scan for the old 30s-per-request.
        # ETag revalidation: unchanged categories answer 304 with no
        # body and we reuse the last JSON.
        key = (kind, category)
        data, headers = _http_json(url, timeout=10,
                                   etag=self._etags.get(key, ""))
        if data is None:  # 304 Not Modified
            return self._raw[key]
        etag = headers.get("ETag") or headers.get("etag")
        if etag:
            self._etags[key] = etag
        self._raw[key] = data
        return data

    def _fetch_all(self) -> dict:
        """All category overviews in parallel: {(kind, cat): data}.

        Sequential fetching was 17 round-trips back to back — easily
        5-30s on a slow connection, and it blocked the first scan.
        Results are still processed in category order by prices().
        """
        from concurrent.futures import ThreadPoolExecutor
        jobs = ([("exchange", c) for c in EXCHANGE_CATEGORIES]
                + [("stash", c) for c in UNIQUE_CATEGORIES])
        out: dict = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {pool.submit(self._overview, kind, cat): (kind, cat)
                       for kind, cat in jobs}
            for fut, key in futures.items():
                try:
                    out[key] = fut.result(timeout=20)
                except RateLimited as e:
                    # Respect Retry-After: pause every refresh
                    # (background, TTL, manual) until it expires;
                    # stale cache keeps serving meanwhile.
                    self._backoff_until = max(
                        self._backoff_until,
                        time.time() + max(60.0, e.retry_after))
                    print(f"[prices] poe.ninja 429, backing off "
                          f"{e.retry_after:.0f}s")
                    continue
                except Exception:  # noqa: BLE001 - skip failed category
                    continue
        return out

    def prices(self, force: bool = False) -> NinjaPrices:
        if not force and self._cache:
            if time.time() < self._backoff_until:
                return self._cache
            if time.time() - self._cache.fetched_at < self.ttl:
                return self._cache
            # Stale-while-revalidate: once prices exist, a scan never
            # waits on the network just because the TTL expired.
            # Serve the stale copy now; one background thread
            # refreshes for the next scan.
            self._refresh_in_background()
            return self._cache
        with self._lock:
            # Another thread may have refreshed while we waited.
            if (not force and self._cache
                    and time.time() - self._cache.fetched_at < self.ttl):
                return self._cache
            if self._cache and time.time() < self._backoff_until:
                return self._cache
            return self._prices_locked()

    def _refresh_in_background(self):
        with self._lock:
            if self._refreshing:
                return
            self._refreshing = True
        def run():
            try:
                with self._lock:
                    self._prices_locked()
            except Exception:  # noqa: BLE001 - stale cache still serves
                pass
            finally:
                with self._lock:
                    self._refreshing = False
        threading.Thread(target=run, daemon=True).start()

    def _prices_locked(self) -> NinjaPrices:
        before = {k: id(v) for k, v in self._raw.items()}
        fetched = self._fetch_all()
        self._last_checked_at = time.time()
        # All-304 revalidation: data didn't change, keep the
        # original fetched_at so price age stays honest (the
        # hourly upstream age, not "just now" every 2 min).
        unchanged = bool(before) and all(
            id(self._raw.get(k)) == v for k, v in before.items())
        if unchanged and self._cache and len(fetched) >= len(before):
            return self._cache
        fetched_at = (self._cache.fetched_at
                      if unchanged and self._cache else time.time())
        out = NinjaPrices(league=self.league, fetched_at=fetched_at)
        for cat in EXCHANGE_CATEGORIES:
            data = fetched.get(("exchange", cat))
            if data is None:
                continue
            core = data.get("core", {})
            if core.get("rates"):
                out.rates = {k: float(v) for k, v in core["rates"].items()}
            # Full item list is top-level "items" (id -> display
            # name, e.g. "alch" -> "Orb of Alchemy", "vaal" ->
            # "Vaal Orb"); core.items only has divine/exalted/chaos.
            # Ignoring it left all basic currency "no poe.ninja
            # price" despite priced lines (2026-12-19).
            names = {i["id"]: i["name"]
                     for i in data.get("items", []) + core.get("items", [])}
            # Most exchange lines only have a slug id ("omen-of-light");
            # title-casing it recovers the display name reliably enough.
            def slug_name(slug: str) -> str:
                # Uncut gems: slug "uncut-skill-gem-18" must become the
                # display/icon name "Uncut Skill Gem (Level 18)" or the
                # stash scan's price lookup by icon name misses.
                m = re.fullmatch(r"uncut-(skill|spirit|support)-gem-(\d+)",
                                 slug)
                if m:
                    return (f"Uncut {m.group(1).capitalize()} Gem "
                            f"(Level {m.group(2)})")
                small = {"of", "the", "to", "and"}
                # Possessives lose their apostrophe in slugs
                # ("medveds-crest..." -> "Medved's Crest...", matching
                # the icon/display name or price lookup misses).
                possessive = {"jewellers": "Jeweller's",
                              "medveds": "Medved's", "olroths": "Olroth's",
                              "uhtreds": "Uhtred's", "voranas": "Vorana's",
                              "runefathers": "Runefather's",
                              "runebinders": "Runebinder's"}
                return " ".join(possessive.get(w, w if w in small
                                               else w.capitalize())
                                for w in slug.split("-"))
            rows = []
            for line in data.get("lines", []):
                name = names.get(line.get("id")) or slug_name(line.get("id", ""))
                value = line.get("primaryValue")
                if name and value is not None:
                    rows.append((name, float(value)))
                    out.by_name.setdefault(name.lower(), (float(value), cat))
            if rows:
                out.categories[cat] = sorted(rows, key=lambda r: -r[1])
        for cat in UNIQUE_CATEGORIES:
            data = fetched.get(("stash", cat))
            if data is None:
                continue
            rows = []
            for line in data.get("lines", []):
                name, value = line.get("name"), line.get("primaryValue")
                if name and value is not None:
                    rows.append((name, float(value)))
                    # Keep the cheapest variant as the headline price.
                    prev = out.by_name.get(name.lower())
                    if prev is None or float(value) < prev[0]:
                        out.by_name[name.lower()] = (float(value), cat)
            if rows:
                out.categories[cat] = sorted(rows, key=lambda r: -r[1])
        if not out.by_name:
            if self._cache is not None:
                return self._cache  # stale prices beat no prices
            raise TradeUnavailable("poe.ninja returned no price data")
        self._cache = out
        return out


# --------------------------------------------------------------------------
# Official trade API (rare/magic gear + live listings)
# --------------------------------------------------------------------------

@dataclass
class Listing:
    amount: float
    currency: str
    divine_value: float | None
    seller: str = ""


@dataclass
class TradeResult:
    query_id: str
    total: int
    listings: list[Listing]
    search_url: str
    mods_total: int = 0
    mods_used: int = 0

    @property
    def median_divine(self) -> float | None:
        # The site sorts by price, so the middle holds even when other
        # listings use a currency without a known rate.
        n = len(self.listings)
        middle = [l.divine_value for l in self.listings[(n - 1) // 2:n // 2 + 1]]
        return median(middle) if middle and all(middle) else None


_LOCAL_WEAPONS = {
    "Bows", "Crossbows", "Claws", "Daggers", "Flails", "Spears", "Wands",
    "Sceptres", "Staves", "Quarterstaves", "One Hand Axes", "One Hand Maces",
    "One Hand Swords", "Two Hand Axes", "Two Hand Maces", "Two Hand Swords",
    "Talismans"}
_LOCAL_ARMOUR = {"Body Armours", "Helmets", "Gloves", "Boots", "Shields",
                 "Bucklers", "Foci"}
_DEFENCE_RE = re.compile(r"Armour|Evasion|Energy Shield|Block", re.I)


def _is_local(mod_text: str, item_class: str) -> bool:
    # Weapon mods are local where a local stat exists. On armour only
    # defences are (attack speed on gloves is general).
    return item_class in _LOCAL_WEAPONS or (
        item_class in _LOCAL_ARMOUR and bool(_DEFENCE_RE.search(mod_text)))


class TradeClient:
    def __init__(self, league: str, poesessid: str = "", rates: dict | None = None):
        self.league = league
        self.cookie = poesessid.strip()
        self.rates = rates or {}
        self._stats: list[tuple[re.Pattern, str, bool]] | None = None
        self._base_types: list[str] | None = None
        self._currency_names: dict[str, str] | None = None
        self.prices: NinjaPrices | None = None
        self._blocked_until = 0.0

    # -- trade site data files (downloaded once, cached on disk) --
    def _load_data(self, kind: str) -> dict:
        CACHE_DIR.mkdir(exist_ok=True)
        cache_file = CACHE_DIR / f"trade_{kind}.json"
        if cache_file.exists() and time.time() - cache_file.stat().st_mtime < 7 * 86400:
            try:
                return json.loads(cache_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
        data, _ = _http_json(f"https://www.pathofexile.com/api/trade2/data/{kind}",
                             cookie=self.cookie)
        cache_file.write_text(json.dumps(data), encoding="utf-8")
        return data

    # -- stat text -> stat id mapping --
    def _load_stats(self) -> list[tuple[re.Pattern, str, bool]]:
        if self._stats is not None:
            return self._stats
        data = self._load_data("stats")
        patterns: list[tuple[re.Pattern, str, bool]] = []
        groups = sorted(data.get("result", []),
                        key=lambda g: 0 if g.get("id") == "explicit" else 1)
        for group in groups:
            if group.get("id") == "pseudo":
                continue  # pseudo stats don't match raw mod text
            for entry in group.get("entries", []):
                text = entry.get("text", "")
                if not text or "#" not in text:
                    continue
                local = text.endswith(" (Local)")
                text = text.removesuffix(" (Local)")
                # "+#% to Fire Resistance" -> regex capturing the number(s)
                regex = re.escape(text).replace(r"\#", r"(-?\d+(?:\.\d+)?)")
                regex = r"\+?" + regex  # item text: "+35% to Fire Resistance"
                patterns.append((re.compile(f"^{regex}$", re.I), entry["id"],
                                 local))
        self._stats = patterns
        return patterns

    def match_mod(self, mod_text: str,
                  item_class: str = "") -> tuple[str, float] | None:
        """Return (stat_id, value) for a mod line, value = mean of its numbers."""
        want_local = _is_local(mod_text, item_class)
        other = None
        for pattern, stat_id, local in self._load_stats():
            m = pattern.match(mod_text.strip())
            if m:
                # Never trade an explicit stat for an implicit or rune one.
                if other and stat_id.split(".")[0] != other[0].split(".")[0]:
                    break
                nums = [float(g) for g in m.groups()]
                hit = stat_id, sum(nums) / len(nums)
                if local == want_local:
                    return hit
                other = other or hit
        return other

    # -- known base types --
    def _load_base_types(self) -> list[str]:
        if self._base_types is not None:
            return self._base_types
        data = self._load_data("items")
        types = {entry["type"] for group in data.get("result", [])
                 for entry in group.get("entries", []) if entry.get("type")}
        self._base_types = sorted(types, key=len, reverse=True)
        return self._base_types

    def resolve_base(self, name: str) -> str:
        """Longest known base type in name (magic names include affixes)."""
        for base in self._load_base_types():
            if re.search(rf"(?<!\S){re.escape(base)}(?!\S)", name):
                return base
        raise TradeUnavailable(f"no known base type in {name!r}")

    def build_query(self, item, roll_fraction: float = 0.85,
                    max_filters: int = 8) -> dict:
        filters = []
        for mod in item.explicit_mods:
            hit = self.match_mod(mod, item.item_class)
            if not hit:
                continue
            stat_id, value = hit
            # Negative mods (e.g. -10% res) shouldn't get a min filter.
            if value <= 0:
                continue
            filters.append({"id": stat_id,
                            "value": {"min": round(value * roll_fraction, 2)},
                            "disabled": False})
            if len(filters) >= max_filters:
                break
        query: dict = {
            "status": {"option": "securable"},  # instant buyout
            "stats": [{"type": "and", "filters": filters}],
            "filters": {"type_filters": {"filters": {"rarity": {
                "option": "unique" if item.rarity == "Unique"
                else "nonunique"}}}},
        }
        # An unidentified unique only shows its base type.
        if item.rarity == "Unique" and item.name and item.name != item.base_type:
            query["name"] = item.name
        elif item.base_type:
            query["type"] = self.resolve_base(item.base_type)
        if item.corrupted:
            query["filters"]["misc_filters"] = {
                "filters": {"corrupted": {"option": "true"}}}
        return query

    def _to_divine(self, amount: float, currency: str) -> float | None:
        cur = currency.lower()
        if cur in ("divine", "div"):
            return amount
        rate = self.rates.get(cur)
        if rate:
            return amount / rate
        if self.prices is None:
            return None
        if self._currency_names is None:
            try:
                self._currency_names = {
                    entry["id"]: entry["text"]
                    for group in self._load_data("static").get("result", [])
                    for entry in group.get("entries", [])
                    if entry.get("id") and entry.get("text")}
            except (TradeUnavailable, RateLimited):
                self._currency_names = {}
        value = self.prices.lookup(self._currency_names.get(cur, ""))
        return amount * value if value else None

    def _request(self, url: str, **kwargs) -> dict:
        try:
            return _http_json(url, cookie=self.cookie, **kwargs)[0]
        except RateLimited as e:
            self._blocked_until = time.time() + e.retry_after
            raise

    def search(self, item, roll_fraction: float = 0.85) -> TradeResult:
        if time.time() < self._blocked_until:
            raise RateLimited(self._blocked_until - time.time())
        league_q = urllib.parse.quote(self.league)
        search_url = f"https://www.pathofexile.com/api/trade2/search/poe2/{league_q}"
        query = self.build_query(item, roll_fraction)
        body = {"query": query, "sort": {"price": "asc"}}
        data = self._request(search_url, body=body, timeout=60)
        result_ids = data.get("result", [])
        total = data.get("total", len(result_ids))
        # Too strict? Retry once with half the stat filters.
        filters = query["stats"][0]["filters"]
        if total == 0 and len(filters) > 2:
            query["stats"][0]["filters"] = filters[: max(2, len(filters) // 2)]
            data = self._request(search_url, body=body, timeout=60)
            result_ids = data.get("result", [])
            total = data.get("total", len(result_ids))
        query_id = data.get("id", "")
        listings: list[Listing] = []
        if result_ids:
            ids = ",".join(result_ids[:10])
            fetch_url = (f"https://www.pathofexile.com/api/trade2/fetch/{ids}"
                         f"?query={urllib.parse.quote(query_id)}&realm=poe2")
            fdata = self._request(fetch_url)
            for entry in fdata.get("result", []):
                if not entry:
                    continue
                price = (entry.get("listing") or {}).get("price") or {}
                amount, currency = price.get("amount"), price.get("currency", "")
                if amount is None:
                    continue
                listings.append(Listing(
                    amount=float(amount), currency=currency,
                    divine_value=self._to_divine(float(amount), currency),
                    seller=(entry.get("listing") or {}).get("account", {}).get("name", ""),
                ))
        web_url = (f"https://www.pathofexile.com/trade2/search/poe2/"
                   f"{league_q}/{query_id}")
        return TradeResult(query_id=query_id, total=total,
                           listings=listings, search_url=web_url,
                           mods_total=len(filters),
                           mods_used=len(query["stats"][0]["filters"]))


def format_price(divine: float | None, rates: dict) -> str:
    """Human price, Pierre's rule (base currency = Divine Orb):
    >= 1 div -> divines; else >= 1 chaos worth -> chaos; else exalted.
    rates = units per Divine ({"exalted": ~305, "chaos": ~21}).
    Precision: div 2 decimals, chaos/ex whole >= 10, 1 decimal < 10.
    Used everywhere: labels, stash/screen summaries, price check,
    category panels, loot session, totals."""
    if divine is None:
        return "?"
    if divine >= 1:
        if divine >= 100:
            return f"{divine:.0f} div"
        text = f"{divine:.2f}".rstrip("0").rstrip(".")
        return f"{text} div"
    chaos = divine * rates.get("chaos", 0)
    if chaos >= 1:
        return f"{chaos:.0f} chaos" if chaos >= 10 else f"{chaos:.1f} chaos"
    ex = divine * rates.get("exalted", 0)
    if ex >= 10:
        return f"{ex:.0f} ex"
    if ex >= 0.95:
        return f"{ex:.1f} ex"
    if ex >= 0.01:
        return f"{ex:.2f} ex"
    return "<0.01 ex"


def format_total_price(divine: float | None, rates: dict) -> str:
    """Total-worth format: like format_price, but sub-divine totals
    also show the exalted equivalent.

    Screenshot 2026-12-20 (Expedition tab): pills 6.1+7.6+9.7+3.0 ex
    and 1.9+7.8 chaos summed to "Stash: 12 chaos" — arithmetically
    right (1 chaos ~= 13 ex at ~334 ex / 25.3 chaos per div, so the
    26.4 ex of pills is only ~2 chaos), but it read as wrong next to
    ex-denominated pills bigger than the total. Showing both
    ("12 chaos \u00b7 154 ex") makes the conversion checkable at a
    glance. >= 1 div stays div-only; < 1 chaos stays ex-only."""
    text = format_price(divine, rates)
    if divine is None or divine >= 1:
        return text
    chaos = divine * rates.get("chaos", 0)
    ex = divine * rates.get("exalted", 0)
    if chaos >= 1 and ex >= 10:
        return f"{text} \u00b7 {ex:.0f} ex"
    return text
