# Exalt Eye — Linux alpha

A Path of Exile 2 price overlay inspired by Divine Flow: price check,
one-shot screen scan, stash icon scan, currency / Expedition / Ritual /
Abyss / Breach price panels, and a session loot tracker. Labels and
panels draw over the game in Borderless / Windowed Fullscreen.

> **Linux alpha** — this is the first Linux build and it needs
> testers, especially on different distros, resolutions and UI
> scales. Found a bug, or have a review / feature idea? Email
> **[exalteye@muse.ai](mailto:exalteye@muse.ai)** or use the
> Discord linked on the website, and include: a **screenshot** of
> the problem, your **distro + session (X11 or Wayland)**,
> **screen resolution / scaling**, how you run PoE2
> (**Heroic / Steam / Lutris / standalone Wine**), and **what
> happened** vs. what you expected. The console output helps a lot.

## Download — pick your OS

| OS | File | Notes |
|---|---|---|
| **Windows** | `exalt-eye-windows-v0.1-alpha.zip` | The original build. Windows OCR, `run.bat`. |
| **Linux** | `exalt-eye-linux-v0.1-alpha.zip` | **This build.** Tesseract OCR, `./install.sh` + `./run.sh`. X11 session recommended (see below). |

The two zips are different builds — do not mix files between them.
Website: https://exalteye-poe2.github.io/exalt-eye/ ·
Discord: https://discord.gg/ZeUa2gASB

## Read this first: X11 vs Wayland, and Heroic

Exalt Eye runs **natively on Linux, next to the game** — not inside
Wine/Proton and not inside Heroic. PoE2 itself can run however you
already run it (Heroic, Steam/Proton, Lutris, Bottles, plain Wine);
the overlay just needs to see the same screen, keyboard and
clipboard.

**An X11 session is the supported setup for this alpha.** Global
hotkeys, click-to-hide, silent one-shot screenshots, exact window
positioning and click-through labels all rely on X11 mechanisms
(pynput / mss / X11 shape extension).

On **native Wayland**, the compositor deliberately blocks most of
that for every app, so expect some or all of:

- global hotkeys not firing while the game (native Wayland) has focus;
- screenshots failing or returning black (installing `grim` on
  Sway/Hyprland, `gnome-screenshot` on GNOME or `spectacle` on KDE
  gives the overlay a compositor-approved capture path — your
  desktop may flash or ask permission);
- label pills appearing in the wrong place, not on top, or blocking
  clicks on their own small rectangle (Esc still hides them);
- clipboard price check (Ctrl+E) not seeing the game's copy
  (`wl-clipboard`'s `wl-paste` is used as a fallback when installed).

If your game runs through **XWayland** (common with Heroic/Wine on
a Wayland desktop), hotkeys and capture often work while the game
window has focus, but this varies by compositor — please report
what works on yours. Logging into an **X11 session** (at the login
screen, e.g. "Plasma (X11)" / "GNOME on Xorg") is the reliable route.

Also for the alpha: **100% display scaling** on the game monitor
(fractional scaling makes screenshot pixels and overlay pixels
disagree, so labels land offset), game on the **primary monitor**,
and **Borderless / Windowed Fullscreen** in game (exclusive
fullscreen hides every overlay, on every OS).

## Install (Linux)

1. Install the system packages — Python 3.11+, Tkinter, Tesseract:

   ```bash
   # Debian / Ubuntu
   sudo apt install python3 python3-venv python3-tk tesseract-ocr
   # Fedora
   sudo dnf install python3 python3-tkinter tesseract
   # Arch
   sudo pacman -S python tk tesseract
   ```

2. Unzip `exalt-eye-linux-v0.1-alpha.zip` anywhere, e.g. `~/exalt-eye`.
3. In that folder:

   ```bash
   ./install.sh   # creates .venv, installs pip dependencies
   ./run.sh       # starts the overlay (console stays open for logs)
   ```

   (`install.sh` checks for Tkinter/Tesseract and prints the distro
   command if missing; it never runs sudo itself. Prefer manual?
   `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`,
   then `.venv/bin/python overlay.py`.)

4. Start PoE2 (Heroic/Steam/…), set **Borderless / Windowed
   Fullscreen**, and try **Ctrl+F** with your stash open.

First stash scan downloads the poe.ninja icon database into
`icons/` (one-time, refreshed weekly). Updating later: unzip the
new Linux zip over the folder, keep your `config.json` and
`icons/`, re-run `./install.sh`, restart `./run.sh`.

## Use

| Hotkey | What it does |
|---|---|
| **Ctrl+E** | Price check: hover an item in game, press it. Sends the game's own Ctrl+C, reads the clipboard, shows poe.ninja price and/or live trade listings + median. Added to your loot session. |
| **Ctrl+F** | **Smart scan**: ONE screenshot, auto-detects **stash + inventory** (icon-matched slots, OCR stack numbers, price label per slot, total-worth pills) or **reward / printed-name window** for **every mechanic** (OCR names + icon-matched reward grid, best pick starred ★). If the first pass finds nothing, the other runs on the same screenshot. Labels only by default. First stash scan downloads ~550 icons into `icons/` (one-time, refreshed weekly). |
| **F4** | Currency exchange helper: live div/chaos/exalted rates, conversions, what 1 div buys, top exchange items, best stackables to sell for chaos. |
| **F6** | Currency + Fragments price panel (divine + exalted). |
| **F7** | Expedition panel: flux, logbooks and runes by value. |
| **F8** | Ritual panel: omens by value — top of the list = best tribute picks. |
| **F9** | Abyss panel: desecration bones (Gnawed/Preserved/Ancient/Altered) and Gaze jewels by value. |
| **F10** | Breach panel: catalysts (plain + Refined), Breachstone and Breach Splinter by value. |
| **F11** | Loot session per map: session + current-map time, div/hour, totals in div/chaos/ex, maps done, avg/map, best drop. **Shift+F11** starts a new map. |
| **Ctrl+Shift+R** | Refresh poe.ninja prices now (ETag, max once/30s; background revalidation every 2 min). |
| **F3** | Keybind editor — rebind any hotkey, applies live, saves to `config.json`. |
| **Esc** | Hide panel/labels. Scan results also hide on mouse click. |

Price display rule everywhere: ≥ 1 divine shows divines, else
≥ 1 chaos worth shows chaos, else exalted (live poe.ninja rates).
Ctrl+F deliberately does **not** price rare gear (uniques +
omens/currency/stackables only) — hover + Ctrl+E for rares.
Named skill/support gems have no poe.ninja price and are left
blank; only uncut gems are priced.

`config.json` holds league, keybinds, opacity and options
(`"show_scan_panel": true` restores the full results panel;
`"stash_labels": false` turns slot labels off). League defaults to
`Conquerors of Wraeclast`.

## How it works / ToS note

One manual keypress = one action: (1) price check sends the game's
own Ctrl+C and reads the clipboard, (2) scans take **one**
screenshot and OCR/icon-match it, (3) prices come from public
poe.ninja / trade APIs. No game-memory reading, no constant
screen-scraping, no automation, no hover pricing. Same approach as
long-standing community price checkers; third-party tools are still
"use at your own risk" — GGG can change policy, and OCR overlays
sit in a greyer area than clipboard tools, which is exactly why
every scan is one-shot and user-triggered.

Linux platform layer (`platform_linux.py`): screenshot via **mss**
→ Pillow ImageGrab → grim/gnome-screenshot/spectacle; OCR via
**Tesseract** (pytesseract); global hotkeys / Ctrl+C / click watcher
via **pynput**; label pills are small borderless windows with
best-effort X11 click-through (python-xlib).

## Known Linux-alpha limitations

- **Wayland** restrictions above — X11 is the supported session.
- Tested geometry comes from the Windows build (mainly 3440×1440,
  default UI scale). Other resolutions/scales are exactly what this
  alpha needs reports on; labels may sit offset until calibrated.
- Tesseract reads small UI text less reliably than Windows OCR:
  printed-name scans (Ctrl+F) and stack counts may miss more often.
  Icon matching (Ctrl+F stash/reward grids) is unaffected.
- Primary monitor only; 100% scaling recommended.
- Rare/magic gear icons are not identified by scans (Ctrl+E them);
  cut skill/support gems are unrecognized; totals are estimates.
- If Heroic/Steam runs the game in a sandbox (Flatpak), clipboard
  sharing with the overlay may need the usual X11/Wayland clipboard
  permissions — running the overlay from a normal terminal (not
  Flatpak) is recommended.

## Troubleshooting

- **Hotkeys do nothing:** almost always Wayland. Log into an X11
  session, or check the console line `[display] session=...`.
  Also confirm no other app grabbed the same combo (F3 to rebind).
- **"Screenshot failed" / blank scan:** exclusive fullscreen, or
  Wayland capture blocked — see the X11/Wayland section; install
  grim/gnome-screenshot/spectacle for the compositor capture path.
- **"No OCR engine: Tesseract is not installed":** install the
  distro package above (the pip package alone is not enough),
  restart `./run.sh`.
- **Ctrl+E says "No item found":** hover the item, game focused,
  Borderless mode. On Wayland try installing `wl-clipboard`.
  Wine/Heroic clipboard sync can lag — press Ctrl+E again.
- **Labels offset / wrong monitor:** 100% scaling, primary
  monitor, default UI scale; send a screenshot + resolution for
  calibration. A manual `"stash_grid"` in `config.json` overrides
  detection for regular tabs.
- **Counts all show 1:** Tesseract missed the stack numbers; send
  `ocr_debug.png` + console output with your report.
- **Prices look stale:** poe.ninja refreshes roughly hourly
  upstream; Ctrl+Shift+R forces a revalidation.

## Bug reports, reviews & ideas (alpha)

**[exalteye@muse.ai](mailto:exalteye@muse.ai)** — include a
screenshot, distro + X11/Wayland, resolution/scaling, how PoE2 is
launched (Heroic/Steam/…), what you pressed, expected vs. got, and
the console output if you can. That combination is usually enough
to reproduce and fix it.

**Unique Collection tab:** owned uniques are large cards with the
name printed in the header band — the stash scan OCRs those
printed names (unique categories only) and pills each owned card;
unowned "???" cards are ignored. Card art itself is not
icon-matched.
