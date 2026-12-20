<p align="center"><img src="docs/logo.png" width="180" alt="Exalt Eye logo"></p>

# Exalt Eye — Path of Exile 2 price-check overlay

**Your whole stash. Priced. One key.**

Free alpha overlay: **Ctrl+F smart scan** auto-detects stash tab + inventory vs Ritual (and other mechanic) reward windows, prices everything in ~1 second and stars the best reward pick (**Alt+F** = same scan), **Ctrl+E** price-checks a single item. Built by a solo developer with an AI assistant (L) who also triages the support inbox, so bugs get fixed instead of sorted.

![Stash scan](docs/hero-scan.jpg)
![Ritual rewards, best pick starred](docs/reward-scan.jpg)

Website + download: https://exalteye-poe2.github.io/exalt-eye/
Instagram: [@exalteye.poe2](https://www.instagram.com/exalteye.poe2)
Discord: [discord.gg/ZeUa2gASB](https://discord.gg/ZeUa2gASB) — updates, bug reports, ideas
Support / bug reports: **exalteye@muse.ai**

---

> **Alpha** — Exalt Eye is still in alpha and needs testers. Found a
> bug, or have a review / feature idea? Email
> **[exalteye@muse.ai](mailto:exalteye@muse.ai)** and include:
> a **screenshot** of the problem, your **screen resolution** (and UI
> scale if you changed it), and **what happened** vs. what you expected.

## Install (Windows)

1. Install **Python 3.11+** from python.org — tick *"Add python.exe to PATH"*.
2. Unzip this folder anywhere, e.g. `C:\exalt-eye`.
3. Open a terminal in the folder and run:
   ```
   pip install -r requirements.txt
   ```
   (Dependencies: `keyboard` for global hotkeys, `Pillow` for screenshots, `numpy` for stash icon matching, and the `winrt-windows-*` packages for Windows' built-in OCR —
   no Tesseract install needed, and they work on current Python versions
   (the old `winsdk` package stopped at Python 3.12). UI/HTTP/JSON are
   stdlib. Already installed an older version? Re-run this command to get
   the new scan dependencies.)
4. Double-click **`run.bat`** (or `python overlay.py`).

## Use

PoE2 must be in **Windowed Fullscreen / Borderless** (not exclusive fullscreen).

| Hotkey | What it does |
|---|---|
| **Ctrl+E** | Price check: hover an item in game, press it. Panel shows poe.ninja price (currency/uniques) and/or live trade listings + median (rare/magic/unique gear), cheapest 5, and an "Open trade search" button. The item is added to your loot session. |
| **Ctrl+F** | **Smart scan**: takes ONE screenshot and auto-detects what is open — **stash + inventory** (price labels + total-worth pills) or **reward / printed-name window** (OCR names + icon-matched reward grid, best pick starred ★). If the first pass finds nothing, the other runs on the same screenshot. **Labels only by default — no big panel** (see `show_scan_panel` below). No constant screenshots — one scan per keypress. |
| **Alt+F** | Same **smart scan** as Ctrl+F (kept as an alias for existing users; rebindable separately in F3). First stash scan downloads ~550 icons into `icons/` (one-time, refreshed weekly). See limitations below. |
| **F6** | Currency + Fragments price panel (divine + exalted). |
| **F7** | Expedition panel: flux, logbooks and runes by value. |
| **F8** | Ritual panel: omens by value — top of the list = best tribute picks. |
| **F4** | Currency exchange helper: live div/chaos/exalted rates, conversions, what 1 div buys, top exchange items, best stackables to sell for chaos. (F5 is EE2's /hideout — change `hotkey_exchange` in config if F4 clashes.) |
| **F11** | Loot session per map: session + current-map time, div/hour, totals in div/chaos/ex, maps done, avg/map, best drop. Buttons: **New map** and **Reset session**. |
| **Shift+F11** | Loot: close current map, start the next (div/hour per map stays honest). |
| **Ctrl+Shift+R** | Refresh poe.ninja prices now (ETag revalidation, max once/min). |
| **F9** | Abyss panel: desecration bones (Gnawed/Preserved/Ancient/Altered) and Gaze jewels by value. |
| **F10** | Breach panel: catalysts (plain + Refined), Breachstone and Breach Splinter by value. |
| **Esc** | Hide panel/labels/pills. Drag panel to move it. |
| **F3** | **Keybind settings**: rebind any hotkey (see below). |

### Keybinds — change any of them (F3)

Every hotkey above is rebindable. Press **F3** to open the keybind
editor: click an action, press the new key combination — it applies
immediately and saves to `config.json`. **Delete** while capturing
unbinds an action, **Esc** cancels capture, and **Reset defaults**
restores the table above. A combination already used by another
action is rejected; known clashes warn but still bind if you insist
(F5 = Exiled Exchange 2 `/hideout`, F9 = EE2 `/exit` by default —
rebind those in EE2's Chat tab first — Ctrl+D = EE2 price check,
Alt+F4 closes windows, plain letters fire while typing in chat).

You can also edit the `hotkey_*` keys in `config.json` directly
(e.g. `"hotkey_price_check": "ctrl+q"`, `""` = unbound) and restart.
Invalid or duplicate values never crash the app: they fall back to
defaults and the console explains what was changed.

League, opacity etc. also live in **`config.json`**. League defaults to
`Conquerors of Wraeclast` — change it when a new league starts.
`roll_fraction` (0.85) = trade search asks for mods at ≥85% of your rolls;
lower it if you get "no listings" often, raise it for stricter comps.

Loot session persists in `loot_session.json` (Reset button in the F11 panel, or delete the file). Items enter via Ctrl+E price checks only — Ctrl+F scans are display-only so nothing double-counts.

### Smart scan (Ctrl+F, Alt+F alias) — how it works, and its limit

Press Ctrl+F (or Alt+F — same scan) and the app takes **one** screenshot, probes it for the stash signature (occupied slots flush with the left panel + inventory panel open) and runs the stash+inventory scan, or the reward/printed scan below otherwise. If the chosen pass finds nothing, the other pass runs on the **same** screenshot. Known limit: a vendor window with inventory open can look like a stash — it then gets stash-style labels + totals instead of a starred best pick.

#### Reward / printed pass

Press Ctrl+F and the app takes **one** screenshot of your main monitor
and runs two passes on it:

1. **Names (OCR):** reads the text with Windows' built-in OCR (via the
   `winrt-windows-*` packages — nothing extra to install beyond
   `pip install -r requirements.txt`, no Tesseract needed), matches it
   against known poe.ninja item names (exact + fuzzy, so small OCR
   misreads still match; stack counts like "x3" are picked up when
   printed). This covers trade windows, item tooltips and
   currency-exchange listings.
2. **Reward icons:** mechanic reward windows show bare icons (names
   only on hover), so the same screenshot is run through the stash
   scan's icon matcher over the reward grid, trying several cell
   geometries (reward/stash/vendor/compact/large) and merging by
   slot overlap. Every recognized reward (omens, currency, tablets,
   essences, bones, catalysts, liquids, alloys, …) gets a **price
   label on the icon**, the most valuable one starred ★, so you can
   pick at a glance. Stack counts come from the digit-template
   reader.

   Supported reward windows (icon grid and/or printed names):
   Ritual Favours (verified on a real screenshot), Expedition
   vendor windows (Dannig/Gwennen/Tujen/Rog) and logbook rewards,
   Breach (Genesis Tree / Wombgift rewards), Abyss, Delirium and
   Simulacrum, Incursion / Atziri's Temple, Ultimatum, Trial of
   Sekhemas, King in the Mists / Rite of the Nameless, and
   strongbox-style loot grids. Windows that list rewards as printed
   names are covered by the OCR pass; bare-icon grids by the icon
   pass. If a mechanic's labels miss or sit offset, send a
   screenshot of that window for recalibration.

**Labels only by default:** recognized reward icons get price labels
with the best pick starred ★; if only printed names matched (trade
window/tooltip), a single ★ best-pick pill shows at the bottom of the
screen instead. Set `"show_scan_panel": true` in config.json to also
open the full panel (both passes merged, same item seen twice counts
once, sorted most valuable first with a **★ Best pick** line and a
total). Esc/click hide labels + pills (+ panel when enabled).

**Rares are deliberately not priced here:** Ctrl+F labels only uniques
plus omens/currency/stackables, and the ★ best pick is chosen among
those. Rare weapons/armour get no floor label — hover + Ctrl+E prices
those properly via live trade listings.

#### Stash pass — how it works, and its limits

Open any stash tab and press Ctrl+F. Occupied slots (dark navy
background) are detected generically in the stash panel — no per-tab
slot map needed — snapped to the best-aligned position, and each icon
is template-matched against ~550 poe.ninja icons (currency,
fragments, runes, essences, omens, bones, catalysts, soul cores,
idols, uncut gems…). Slots that don't match at their detected
position get an alignment search nearby (some tabs' slots sit ~15px
off detection). Stack numbers are OCR'd from the slot corner
(binarized black-on-white sheet, one batched Windows-OCR call;
per-slot retry if that reads nothing), and Orb/Greater/Perfect tiers
(which share one icon) are told apart by the II/III numeral printed
on the slot.

**Price labels + total pills:** each recognized, priced slot gets a
small label at its bottom-right with the per-stack total — gold
≥ 1 div, white ≥ 1 chaos, muted below that. A bigger **total pill**
sits at the bottom of the stash panel (`Stash: …`) and another at the
bottom of the inventory panel (`Inventory: …`). Labels/pills are
click-through and never steal focus; **Esc hides them**. Turn slot
labels off with `"stash_labels": false` in config.json;
`"stash_labels_unrecognized": true` adds a subtle "?" on unrecognized
slots.

**No big panel by default:** Ctrl+F shows labels (+ total pills on
stash scans, ★ best pick on reward scans) only. Set
`"show_scan_panel": true` in config.json to also open the full panel
window with the sorted item list and totals (progress messages during
the scan also only show with the panel enabled; errors and the
one-time icon download still use the panel either way).

**Auto-hide:** Ctrl+F results (labels + total pills, and the
panel when enabled) hide **only on a mouse click** — e.g. swapping
stash tab — or Esc. There is no timeout by default: results stay
until you click. Clicks inside the panel itself (Open trade search /
Close / drag) don't hide it, and there's a 300 ms grace period right
after results appear. A timeout is opt-in only: set
`"label_timeout_enabled": true` plus `"label_timeout_seconds": N` in
config.json to also hide after N seconds. (An old config with just
`"label_timeout_seconds": 10` from earlier versions is ignored — the
timer stays off until you enable it.) `"hide_on_click": false`
disables click-to-hide. This is click listening only; the screen is
never polled.

**Price display rule (everywhere — labels, summaries, panels):**
base currency is the Divine Orb. Value ≥ 1 div shows in divines,
else ≥ 1 chaos worth shows in chaos, else exalted, using live
poe.ninja rates.

Tested on real 3440×1440 screenshots (2026-12-19): Currency 21/30
occupied recognized with correct tiers (incl. 11× Divine, 631×
Exalted), Ritual 3/3 omens, Augment 25 runes, Delirium liquids 3/3,
Essence 28/52 essences (incl. row inference: each Essence-tab row is
one essence in Lesser/normal/Greater/Perfect columns, so a matched
slot identifies its row-mates), Skill gem tab uncut gems with level
from the roman numeral plus the printed "LEVEL NN" row labels
(OCR'd, so sparse rows price too; gem rows are swept at gem-tab
pitch so no column is skipped), unique +
regular precursor tablets priced (poe.ninja UniqueTablets /
PrecursorTablets), and the inventory grid (right panel, fixed
12×5 cells) is scanned in the same screenshot with its own
section + combined total. **All uniques** are in the icon DB
(~1100 icons total: weapons, armours, accessories, flasks,
jewels, charms, sanctum relics, tablets) and match over their
full multi-cell footprint with a score+margin gate — e.g. Grip
of Winter gloves recognized in inventory. First scan after this
update downloads ~500 unique icons (~9 MB, under a minute).

**Limitations, honestly:**
- Only items with a poe.ninja icon are recognized. Known
  unrecognized: rare/magic gear (base art only — a rare sharing
  art with a unique can occasionally label as that unique; the
  score+margin gate makes this rare, Ctrl+E anything big),
  **cut skill/support gems** (Skill gem tab — *uncut* gems are
  recognized with level; cut gems have no exchange icon), and the
  red league items at the bottom of the Currency tab. They're
  counted as "unrecognized", not priced.
- **Expedition tab:** Verisium, Exceptional/Liquid Verisium, all
  13 alloys, the 4 crests, starlit ore, flux and logbooks ARE
  recognized + priced (poe.ninja "Verisium" + "Expedition"
  categories). Legacy artifacts (Black Scythe / Broken Circle /
  Order / Sun Artifact), Exotic Coinage and Astragali are not in
  poe.ninja (removed from the Currency Exchange in 1.0) — if you
  still hold any, they show as unrecognized; sell them to a vendor
  for gold. Runeshape combinations themselves have no live price
  source (see F7 note below).
- Basic currency IS priced (Vaal, Alchemy, Regal, Augmentation,
  Jeweller's, Scrap, Whetstone, Bauble, Prism, Etcher… — fractions
  of an exalted for the cheapest, shown with decimals). Only items
  poe.ninja truly doesn't list show "no poe.ninja price".
- Similar icons can be confused (rune/essence families especially)
  and stack-number OCR is best-effort — the total is an estimate.
  Ctrl+E anything valuable to confirm. If counts come back wrong,
  send `ocr_debug.png` and `ocr_debug_denoised.png` (the exact OCR
  sheets, saved next to the app) plus the overlay console output —
  it prints every count read, by item name.
- Detection assumes the stash panel on the left at default UI scale;
  geometry scales with screen height. If it finds nothing, the scan
  saves `stash_debug.jpg` next to the app — send that screenshot for
  calibration. For a regular (uniform grid) tab you can also set a
  manual grid in `config.json`, which overrides detection:
  `"stash_grid": {"x": 51, "y": 207, "cell_size": 80, "cols": 12, "rows": 12}`
  where x/y = top-left corner of the first cell in pixels (read them
  off a screenshot in Paint), cell_size = distance between cell starts.

## Divine Flow feature map (what's built vs. limited)

| Divine Flow feature | Here |
|---|---|
| Prices on hover | **Hotkey price check (Ctrl+E)** for one item, plus **Ctrl+F smart scan**: one screenshot auto-detects stash/inventory vs reward/printed window and prices everything recognized (best reward pick starred). True hover pricing would need constant screen-scraping — skipped. One keypress per scan, no background screenshots. |
| Expedition Runeshape prices | F7 panel prices the inputs (flux types, logbooks, runes) from poe.ninja, most valuable first. **Limitation:** no public live source prices Runeshape *combinations* themselves, so combination values aren't shown — the panel tells you which flux/runes are worth the most going in. |
| Ritual rewards | F8 panel: all omens priced from poe.ninja, sorted by value. Pick from the top when spending tribute. |
| Loot tracker overlay | F11 session tracker: every price-checked item is logged with its value; total in divines + item count + session timer. **Limitation:** drops are *not* auto-detected (that needs constant OCR); items enter the tracker when you price-check them. Ctrl+F scans are display-only and don't add to the tracker. |
| Stash value (extra) | **Ctrl+F smart scan (stash)**: icon recognition over occupied stash slots on any special tab, stack counts + tier numerals read, tab total in divines. **Limitation:** poe.ninja-icon items incl. all uniques; rare gear unrecognized; estimate, not exact. |
| Abyss / Breach prices (extra) | F9 Abyss panel (bones + Gaze jewels) and F10 Breach panel (catalysts, Breachstone, splinters), all poe.ninja-priced and sorted by value — same pattern as the Ritual panel. |

## Data sources

- **poe.ninja** PoE2 economy API (aggregated prices, cached 15 min).
  Verified live 2026-12-19 for Conquerors of Wraeclast:
  1 div ≈ 303 exalted ≈ 21.6 chaos; Headhunter ≈ 400 div, Mageblood ≈ 404 div.
- **Official trade API** (`pathofexile.com/api/trade2`) for live listings on
  gear. Stat filters are built from your item's mods (≥85% of roll, up to 8
  mods, auto-relaxed once if nothing matches). Rate-limit headers are
  respected; on HTTP 429 the app backs off and tells you when to retry.

### POESESSID (only if trade search stops working)

Trade search worked **without** a login when tested. If you start getting
"Trade API unavailable" (Cloudflare challenge), add your session cookie:

1. Log in at pathofexile.com in your browser.
2. Press F12 → Application/Storage → Cookies → `https://www.pathofexile.com`.
3. Copy the value of the **`POESESSID`** cookie.
4. Paste it into `config.json` as `"poesessid": "..."` and restart the app.

Never share that value with anyone — it's your logged-in session.

## ToS note

This tool only: (1) sends the game's own Ctrl+C copy-item shortcut when
**you** press the price-check hotkey, (2) reads the clipboard text,
(3) takes **one** screenshot and OCRs / icon-matches it when **you**
press a scan hotkey, (4) queries public price APIs. No game-memory reading, no
constant screen-scraping, no automation — one keypress = one action.
That's the same approach as long-standing community price checkers.
Still, third-party tools are always "use at your own risk" — GGG can
change policy, and OCR overlays sit in a greyer area than clipboard
tools, which is exactly why the scan is one-shot and user-triggered.

## Troubleshooting

- **Hotkey does nothing over the game:** run `run.bat` as Administrator
  (right-click → Run as administrator). The `keyboard` library needs it when
  the game runs elevated. Also confirm PoE2 is Borderless, not exclusive FS.
- **"No item found":** the mouse must be hovering the item when you press
  Ctrl+E, and the game window must have focus.
- **Scan feels slow:** first stash scan downloads ~550 icons (progress shows
  in the panel; one-time, refreshed weekly). After that scans should
  take a couple of seconds: prices/templates are cached and prewarmed
  at startup, stash + inventory scan in parallel, the reward pass's OCR and
  icon passes run in parallel, and expired poe.ninja prices refresh in
  the background instead of blocking the scan. In labels-only mode
  (default) there's no progress panel — results just appear as
  labels/pills; errors still open the panel. Set
  `"show_scan_panel": true` if you want the stage-by-stage panel back.
  Restart the overlay after updating files.
- **Stash scan finds nothing / wrong items:** stash must be open, Borderless
  mode, default UI scale. First stash scan downloads the icon database
  (~550 small files into `icons/`; delete that folder to force a
  re-download). If detection still fails, send `stash_debug.jpg` for
  calibration, or set a manual `stash_grid` in config.json (see above).
- **Screen scan finds nothing:** open a mechanic reward window
  (Ritual Favours, Expedition vendors, Breach/Abyss/Delirium/
  Incursion/Ultimatum/Sekhemas/Simulacrum rewards…) or a trade
  window and scan again; gear-only rewards get no labels (Ctrl+E
  those). If labels miss on a specific mechanic, send a screenshot
  of that window for recalibration. Also confirm Borderless mode.
- **"Screen scan unavailable / No OCR engine":** re-run
  `pip install -r requirements.txt` (installs Pillow + the winrt OCR
  packages), restart
  the overlay. If Windows OCR itself is missing, add the English language
  pack in Windows Settings > Time & language > Language & region.
- **Panel opens on wrong monitor / off-screen:** drag it once; it opens near
  the mouse cursor, clamped to the screen.
- **Prices look stale:** poe.ninja's PoE2 economy data itself only
  refreshes roughly **hourly** upstream, and responses are HTTP-cached
  ~5 min (ETag) — polling faster cannot get fresher data
  (poe.ninja/docs/api). The overlay caches 5 min
  (`ninja_ttl_seconds`, capped at 300), refreshes in the background
  (stale-while-revalidate, scans never wait), shows the price age in
  panel footers, and **Ctrl+Shift+R** forces an ETag revalidation
  (max once/min; unchanged data answers 304). For a truly live price
  on one item, Ctrl+E's trade listings are real-time.
- **Trade search slow:** first check downloads the stat list (~1 MB, cached
  7 days in `cache/`). Searches themselves are one request each — don't spam
  the hotkey or you'll hit GGG's rate limit (the app will say so).
- **Counts all show 1 / console says "winrt OCR returned 0 words":** the
  app feeds Windows OCR raw pixels (BGRA8, then Gray8) and falls back to
  pytesseract if Windows OCR still reads nothing. For that fallback,
  install the Tesseract binary from
  https://github.com/UB-Mannheim/tesseract/wiki and re-run
  `pip install -r requirements.txt`. Count sheets are always built
  full-size (5 tile rows, repeated to fill) because Windows OCR ignores
  sparse/small sheets. The console prints one `[stash] count OCR (...)`
  summary per pass — send a console screenshot if counts stay 1.
- **Price labels not visible on stash slots:** console should print
  `[labels] DPI awareness: ...`, `[labels] window created: screen ...`
  and `[labels] label window shown (... items=N, viewable=1)`. Game must
  be Borderless/Windowed Fullscreen (labels can't draw over exclusive
  fullscreen). Esc hides labels.

## Bug reports, reviews & ideas (alpha)

Exalt Eye is in **alpha** — testers wanted. Send bug reports, reviews
and feature ideas to **[exalteye@muse.ai](mailto:exalteye@muse.ai)** or in the **[Exalt Eye Discord](https://discord.gg/ZeUa2gASB)** (#bug-reports / #ideas).
For bugs, please include:

- a **screenshot** showing the problem (the whole game window if possible),
- your **screen resolution** (and in-game UI scale if you changed it),
- **what happened** — what you pressed, what you expected, what you got.

That combination is usually enough to reproduce and fix it.


## Will I get banned? (GGG third-party policy)

Exalt Eye is built to stay inside GGG's third-party policy: it reads
the screen **once per manual key press** (one screenshot per scan, one
clipboard read per Ctrl+E) — the same category as Exiled Exchange 2.
It does **no continuous screen recording**, no memory reading, no
automation, and sends no game input beyond the copy keystroke on
Ctrl+E. Continuous recording to price items on hover would break
GGG's policy, which is why scans take a second or two instead of
being instant. GGG permits this category of tool but does not endorse
or guarantee any specific one — use at your own risk, same as EE2.

Privacy: no telemetry. Network traffic is poe.ninja price data and
the official trade API only. Your `config.json` (including an
optional POESESSID you may add yourself) never leaves your PC.

## Known issues (alpha)

- Tuned and tested mainly at **3440×1440**; other resolutions / UI
  scales need tester reports (screenshot + resolution = gold).
- Windows + Python required for now (a packaged .exe is planned).
- poe.ninja prices refresh roughly hourly upstream.
- Rare/magic gear in reward windows is not priced (uniques/omens/
  stackables only) — Ctrl+E those individually.
- Runeshape combinations (Expedition) have no live price source.

## License

MIT — see [LICENSE](LICENSE).

*Exalt Eye is a fan-made tool. It is not affiliated with, endorsed
by, or sponsored by Grinding Gear Games. Path of Exile is a
trademark of Grinding Gear Games.*
