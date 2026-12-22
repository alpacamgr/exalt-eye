"""Exalt Eye — PoE2 price overlay: price check + currency/expedition/ritual/abyss/
breach panels + session loot tracker + one-shot screen scan, in one
always-on-top window.

How it works:
- Price check: you press ONE hotkey while hovering an item. The app sends
  Ctrl+C (the game's own copy-item shortcut), reads the clipboard text,
  and prices it via poe.ninja + the official trade API.
- Smart scan (Ctrl+F): ONE
  screenshot. Cheap probes on it (stash-region slots + inventory
  panel) decide stash+inventory vs reward/printed window; the
  other pass runs as fallback on the SAME screenshot if the first
  finds nothing. Reward/printed = OCR of visible item NAMES plus
  icon matching of the reward grid, best pick starred. Labels-only
  by default (total pills on stash scans);
  "show_scan_panel": true in config.json restores the full panel.
  No constant screenshots, no memory reading.

Run:  python overlay.py        (see README.md)
"""
from __future__ import annotations

import ctypes
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
import time
import tkinter as tk
import webbrowser
from pathlib import Path

import keyboard  # global hotkeys + sending Ctrl+C

from item_parser import parse_item
from price_sources import (NinjaClient, RateLimited, TradeClient,
                           TradeUnavailable, format_price, format_total_price,
                           price_age_text)
from screen_scan import ScanUnavailable, build_name_index, capture_origin, \
    capture_screen, \
    consensus_printed_matches, match_lines, merge_ocr_matches, \
    merge_printed_unique_matches, \
    left_panel_matches, ocr_image_line_boxes, \
    ocr_left_panel_retry_lines, ocr_missing_printed_rows, \
    unique_collection_matches
from stash_scan import (DEBUG_PATH, INVENTORY_GEOMETRY, INVENTORY_REGION,
                        StashScanUnavailable,
                        _load_manifest, _manifest_fresh, detect_inventory_slots,
                        detect_slots,
                        ensure_icons, grid_from_config,
                        load_templates_with_meta, prewarm_uniques,
                        scan_inventory, scan_reward_window, scan_slots,
                        scan_stash)

APP_DIR = Path(__file__).parent
CONFIG_PATH = APP_DIR / "config.json"
LOOT_PATH = APP_DIR / "loot_session.json"

DEFAULT_CONFIG = {
    "league": "Conquerors of Wraeclast",
    "hotkey_price_check": "ctrl+e",
    "hotkey_scan": "ctrl+f",
    "hotkey_currency": "f6",
    "hotkey_expedition": "f7",
    "hotkey_ritual": "f8",
    "hotkey_loot": "f11",
    "hotkey_abyss": "f9",
    "hotkey_breach": "f10",
    # F4: free next to EE2's F5=/hideout, F9=/exit (F9 is Abyss
    # here — Pierre rebound EE2). Change in config if it clashes.
    "hotkey_exchange": "f4",
    "hotkey_refresh_prices": "ctrl+shift+r",
    "hotkey_loot_new_map": "shift+f11",
    "hotkey_hide": "esc",
    # F3: free next to EE2's F5=/hideout, F9=/exit and this app's
    # F4/F6-F11 panels. Opens the keybind editor.
    "hotkey_settings": "f3",
    "poesessid": "",
    "roll_fraction": 0.85,
    # poe.ninja PoE2 data refreshes ~hourly upstream, CDN cache
    # ~5-10 min (ETag) — background revalidation every 2 min +
    # stale-while-revalidate on scan catch the hourly update
    # within ~2 min; TTL capped at 300 in NinjaClient (an old
    # config's 900 is treated as 300, 300 still revalidates in
    # background). Ctrl+Shift+R forces a revalidation now
    # (max once/30s; 304s make it near-instant, 429 backs off).
    "ninja_ttl_seconds": 120,
    "opacity": 0.92,
    "stash_labels": True,       # price labels drawn on stash slots
    "stash_labels_unrecognized": False,  # "?" on unrecognized slots
    # Ctrl+F results are labels-only by default: price
    # labels on the slots + a total-worth pill at the bottom of
    # the stash and inventory panels, star on the best
    # reward pick. Set true to also open the full panel
    # window with the sorted item list + totals.
    "show_scan_panel": False,
    # Ctrl+F results: hide labels + panel on any mouse click
    # (e.g. swapping stash tab). Click-only by default — results stay
    # until a click (or Esc). A timeout is opt-in: it only applies
    # when "label_timeout_enabled" is true, so an old config carrying
    # the previously shipped "label_timeout_seconds": 10 does NOT
    # bring the timer back. Click listening only — no screen polling
    # (GGG overlay rules).
    "hide_on_click": True,
    "label_timeout_enabled": False,
    "label_timeout_seconds": 0,  # used only if label_timeout_enabled
}


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            pass
    else:
        CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    cfg.pop("hotkey_stash_scan", None)  # legacy Alt+F, removed
    return cfg


# --------------------------------------------------------------------------
# Keybinds — every action rebindable (F3 settings panel or config.json)
# --------------------------------------------------------------------------

# (config key, label shown in the editor). Order = editor order.
HOTKEY_ACTIONS = (
    ("hotkey_price_check", "Price check (hover item)"),
    ("hotkey_scan", "Smart scan (stash / reward / printed)"),
    ("hotkey_exchange", "Currency exchange helper"),
    ("hotkey_currency", "Currency panel"),
    ("hotkey_expedition", "Expedition panel"),
    ("hotkey_ritual", "Ritual panel"),
    ("hotkey_abyss", "Abyss panel"),
    ("hotkey_breach", "Breach panel"),
    ("hotkey_loot", "Loot session"),
    ("hotkey_loot_new_map", "Loot: new map"),
    ("hotkey_refresh_prices", "Refresh prices"),
    ("hotkey_hide", "Hide panel / labels"),
    ("hotkey_settings", "Keybind settings"),
)
HOTKEY_DEFAULTS = {k: DEFAULT_CONFIG[k] for k, _ in HOTKEY_ACTIONS}
_MODIFIERS = ("ctrl", "alt", "shift", "win")
_MOD_ALIASES = {"control": "ctrl", "ctl": "ctrl", "option": "alt",
                "windows": "win", "super": "win", "meta": "win",
                "cmd": "win", "command": "win"}
_KEY_ALIASES = {"escape": "esc", "return": "enter", "del": "delete",
                "ins": "insert", "pgup": "page up", "pgdn": "page down",
                "pageup": "page up", "pagedown": "page down",
                "spacebar": "space", "capslock": "caps lock",
                "numlock": "num lock", "scrolllock": "scroll lock",
                "printscreen": "print screen", "prtsc": "print screen"}
_NAMED_KEYS = {
    "esc", "space", "tab", "enter", "backspace", "delete", "insert",
    "home", "end", "page up", "page down", "up", "down", "left",
    "right", "caps lock", "num lock", "scroll lock", "print screen",
    "pause", "menu",
} | {f"f{i}" for i in range(1, 25)}


def normalize_hotkey(value):
    """Canonical combo string ('ctrl+shift+r') or '' if disabled.

    None when invalid. Accepts any modifier order, aliases
    (control/escape/win...), spaces and case. Empty string = the
    action is intentionally unbound. Pure — unit tested."""
    if value is None:
        return None
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if not text:
        return ""
    parts = [p.strip() for p in text.replace("-", "+").split("+")]
    if any(not p for p in parts):
        return None
    mods, key = [], None
    for part in parts:
        part = _MOD_ALIASES.get(part, part)
        part = _KEY_ALIASES.get(part, part)
        if part in _MODIFIERS:
            if part in mods:
                return None
            mods.append(part)
        elif key is None:
            key = part
        else:
            return None  # two non-modifier keys
    if key is None:
        return None  # modifiers only
    if key not in _NAMED_KEYS and len(key) != 1:
        return None
    ordered = [m for m in _MODIFIERS if m in mods]
    return "+".join(ordered + [key])


def display_hotkey(combo: str) -> str:
    """'ctrl+shift+r' -> 'Ctrl+Shift+R'; '' -> '(unbound)'."""
    if not combo:
        return "(unbound)"
    names = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Shift",
             "win": "Win", "esc": "Esc"}
    return "+".join(names.get(p, p.upper() if len(p) == 1 else p.title())
                    for p in combo.split("+"))


def hotkey_warnings(combo: str, config_key: str = "") -> list:
    """Known-conflict warnings for a normalized combo. Pure.

    Warnings never block binding — the user's setup wins — they
    just surface in the editor/console so clashes are a choice."""
    warns = []
    if not combo:
        if config_key in ("hotkey_hide", "hotkey_settings"):
            warns.append("Unbound: you can only reopen this via "
                         "config.json + restart.")
        return warns
    if combo == "f5":
        warns.append("F5 is Exiled Exchange 2's /hideout by default.")
    if combo == "f9":
        warns.append("F9 is Exiled Exchange 2's /exit by default "
                     "(boots you to character selection) — rebind "
                     "it in EE2's Chat tab or pick another key.")
    if combo == "ctrl+d":
        warns.append("Ctrl+D is Exiled Exchange 2's price check "
                     "by default.")
    if combo == "ctrl+c":
        warns.append("Ctrl+C is the game's copy-item shortcut; "
                     "binding it here will fight price check.")
    if combo == "alt+f4":
        warns.append("Alt+F4 closes the focused window.")
    if combo.startswith("win+"):
        warns.append("Win combos are often reserved by Windows.")
    if combo == "esc" and config_key != "hotkey_hide":
        warns.append("Esc also closes game windows/menus.")
    if "+" not in combo and len(combo) == 1 and combo.isalnum():
        warns.append("Plain letter/number keys fire while typing "
                     "in chat — a modifier or F-key is safer.")
    return warns


def sanitize_hotkeys(cfg: dict):
    """(hotkeys, problems) — validated binds for every action.

    Invalid values fall back to the action's default; duplicates
    keep the first action and fall back the later one (unbinding
    it if its default is taken too). Never raises: a hand-edited
    config.json can't stop the overlay starting. Pure."""
    hotkeys, problems, taken = {}, [], {}
    for config_key, label in HOTKEY_ACTIONS:
        raw = cfg.get(config_key, HOTKEY_DEFAULTS[config_key])
        combo = normalize_hotkey(raw)
        if combo is None:
            problems.append(
                f"{label}: invalid keybind {raw!r}, using default "
                f"{display_hotkey(HOTKEY_DEFAULTS[config_key])}")
            combo = HOTKEY_DEFAULTS[config_key]
        if combo and combo in taken:
            fallback = HOTKEY_DEFAULTS[config_key]
            problems.append(
                f"{label}: {display_hotkey(combo)} already bound to "
                f"{taken[combo]}")
            combo = fallback if fallback not in taken else ""
            problems.append(
                f"{label}: using {display_hotkey(combo)} instead")
        hotkeys[config_key] = combo
        if combo:
            taken[combo] = label
    return hotkeys, problems


def find_duplicate(hotkeys: dict, config_key: str, combo: str):
    """Label of another action already using combo, else None."""
    if not combo:
        return None
    for key, label in HOTKEY_ACTIONS:
        if key != config_key and hotkeys.get(key) == combo:
            return label
    return None


_TK_KEYSYMS = {
    "escape": "esc", "return": "enter", "kp_enter": "enter",
    "space": "space", "tab": "tab", "backspace": "backspace",
    "delete": "delete", "insert": "insert", "home": "home",
    "end": "end", "prior": "page up", "next": "page down",
    "up": "up", "down": "down", "left": "left", "right": "right",
    "caps_lock": "caps lock", "num_lock": "num lock",
    "scroll_lock": "scroll lock", "print": "print screen",
    "pause": "pause", "menu": "menu",
}
_TK_MODIFIER_KEYSYMS = {
    "control_l", "control_r", "alt_l", "alt_r", "shift_l", "shift_r",
    "super_l", "super_r", "win_l", "win_r", "meta_l", "meta_r",
}


def combo_from_tk_event(keysym: str, state: int):
    """Tk KeyPress (keysym, state) -> normalized combo or None.

    None for a bare modifier press (keep waiting for the real key)
    or an unmappable key. State bits: shift 0x1, ctrl 0x4,
    alt 0x8/0x20000 (Mod1/Mod3 vary by platform), win 0x40. Pure."""
    sym = (keysym or "").lower()
    if sym in _TK_MODIFIER_KEYSYMS:
        return None
    key = _TK_KEYSYMS.get(sym, sym)
    if key.startswith("kp_"):
        key = key[3:]
    mods = []
    if state & 0x4:
        mods.append("ctrl")
    if state & 0x8 or state & 0x20000:
        mods.append("alt")
    if state & 0x1:
        mods.append("shift")
    if state & 0x40:
        mods.append("win")
    # Shifted punctuation reports the shifted glyph; keep the base
    # key so the bind matches what `keyboard` sees.
    shifted = {"!": "1", "@": "2", "#": "3", "$": "4", "%": "5",
               "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
               "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\",
               ":": ";", '"': "'", "<": ",", ">": ".", "?": "/",
               "~": "`"}
    if "shift" in mods and key in shifted:
        key = shifted[key]
    return normalize_hotkey("+".join(mods + [key]))


def save_hotkeys(hotkeys: dict, path=None) -> None:
    """Persist binds into config.json, preserving other settings."""
    path = Path(path) if path else CONFIG_PATH
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, json.JSONDecodeError):
        data = {}
    for config_key, _label in HOTKEY_ACTIONS:
        data[config_key] = hotkeys.get(config_key, "")
    path.write_text(json.dumps(data, indent=2) + "\n",
                    encoding="utf-8")


# --------------------------------------------------------------------------
# Auto-hide for Ctrl+F results (labels + panel)
# --------------------------------------------------------------------------

CLICK_GRACE_SECONDS = 0.3  # ignore clicks right after results appear


def auto_hide_settings(cfg: dict) -> tuple[float, bool]:
    """(timeout_seconds, hide_on_click) from config, validated.

    Click-only by default: the timeout is opt-in via
    "label_timeout_enabled": true. Without that flag the timeout is
    0 (never) regardless of "label_timeout_seconds" — in particular
    an old config with the previously shipped value 10 is ignored,
    so updating never silently restores the timer. When enabled,
    label_timeout_seconds defaults to 10 and invalid values fall
    back to 10; 0 (or negative) = never. Pure — unit tested."""
    if not cfg.get("label_timeout_enabled", False):
        timeout = 0.0
    else:
        try:
            timeout = float(cfg.get("label_timeout_seconds", 10))
        except (TypeError, ValueError):
            timeout = 10.0
        if timeout != timeout:  # NaN
            timeout = 10.0
        timeout = max(timeout, 0.0)
    hide_on_click = cfg.get("hide_on_click", True)
    return timeout, bool(hide_on_click)


def should_hide_on_click(now: float, armed_at, x: int, y: int,
                         panel_bounds=None,
                         grace: float = CLICK_GRACE_SECONDS) -> bool:
    """Decide whether a global click hides scan results. Pure.

    No hide when not armed, during the grace period after showing
    (the click that opened the stash tab / reward window must not
    instantly clear the results), or when the click lands inside the
    panel itself (Open trade search / Close / drag keep working)."""
    if armed_at is None or now - armed_at < grace:
        return False
    if panel_bounds is not None:
        bx, by, bw, bh = panel_bounds
        if bx <= x < bx + bw and by <= y < by + bh:
            return False
    return True


class GlobalClickWatcher:
    """Windows WH_MOUSE_LL hook reporting mouse-button presses.

    Observe-only: the callback always forwards via CallNextHookEx, so
    clicks are never blocked or delayed beyond a trivial check, and
    nothing is sent to the game. Injected (synthetic) clicks are
    ignored. No-op off Windows. Runs its own message-loop thread."""

    _DOWN_MESSAGES = (0x0201, 0x0204, 0x0207, 0x020B)  # L/R/M/X down
    _LLMHF_INJECTED = 0x1

    def __init__(self, callback):
        self._callback = callback
        self._hook = None
        self._proc = None  # keep alive for the hook's lifetime

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        threading.Thread(target=self._run, daemon=True,
                         name="click-watcher").start()
        return True

    def _run(self):
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
        except Exception as e:  # noqa: BLE001 - feature just stays off
            print(f"[auto-hide] click watcher unavailable: {e!r}")
            return

        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        class MSLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("pt", POINT),
                        ("mouseData", ctypes.c_uint32),
                        ("flags", ctypes.c_uint32),
                        ("time", ctypes.c_uint32),
                        ("dwExtraInfo", ctypes.c_size_t)]

        class MSG(ctypes.Structure):
            _fields_ = [("hwnd", ctypes.c_void_p),
                        ("message", ctypes.c_uint),
                        ("wParam", ctypes.c_size_t),
                        ("lParam", ctypes.c_ssize_t),
                        ("time", ctypes.c_uint32),
                        ("pt", POINT)]

        hookproc = ctypes.WINFUNCTYPE(
            ctypes.c_ssize_t, ctypes.c_int,
            ctypes.c_size_t, ctypes.c_ssize_t)
        user32.CallNextHookEx.restype = ctypes.c_ssize_t
        user32.CallNextHookEx.argtypes = [
            ctypes.c_void_p, ctypes.c_int,
            ctypes.c_size_t, ctypes.c_ssize_t]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int, hookproc, ctypes.c_void_p, ctypes.c_uint]
        kernel32.GetModuleHandleW.restype = ctypes.c_void_p
        kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]

        def proc(n_code, w_param, l_param):
            try:
                if n_code >= 0 and w_param in self._DOWN_MESSAGES:
                    info = ctypes.cast(
                        l_param,
                        ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                    if not info.flags & self._LLMHF_INJECTED:
                        self._callback(info.pt.x, info.pt.y)
            except Exception:  # noqa: BLE001 - never break the hook
                pass
            return user32.CallNextHookEx(
                self._hook, n_code, w_param, l_param)

        self._proc = hookproc(proc)
        self._hook = user32.SetWindowsHookExW(
            14, self._proc, kernel32.GetModuleHandleW(None), 0)
        if not self._hook:
            print("[auto-hide] click watcher hook failed; "
                  "click-to-hide off (Esc still works)")
            return
        print("[auto-hide] click watcher active "
              "(scan results hide on click)")
        msg = MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))


# --------------------------------------------------------------------------
# Stash price labels (drawn on the slots themselves)
# --------------------------------------------------------------------------

def mask_pill_rects(img, rects):
    """Erase previously drawn pills from a fresh capture in place.

    Ctrl+F no longer clears labels before capture (flicker on
    every tab switch, Pierre 2026-12-21 video c6497485): old
    pills stay on screen during the scan and are swapped
    atomically, so their pixels must not contaminate matching/
    OCR. Each rect is filled with the median colour of its
    border ring (slot/panel background), expanded 2px."""
    if not rects:
        return img
    try:
        import numpy as _np
        arr = _np.asarray(img).copy()
        H, W = arr.shape[:2]
        for x0, y0, x1, y1 in rects:
            x0 = max(0, int(x0) - 2); y0 = max(0, int(y0) - 2)
            x1 = min(W, int(x1) + 3); y1 = min(H, int(y1) + 3)
            if x1 <= x0 or y1 <= y0:
                continue
            ring = _np.concatenate([
                arr[max(0, y0 - 2):y0, x0:x1].reshape(-1, arr.shape[2]),
                arr[y1:y1 + 2, x0:x1].reshape(-1, arr.shape[2]),
                arr[y0:y1, max(0, x0 - 2):x0].reshape(-1, arr.shape[2]),
                arr[y0:y1, x1:x1 + 2].reshape(-1, arr.shape[2])])
            fill = _np.median(ring, axis=0) if len(ring) else 0
            arr[y0:y1, x0:x1] = fill
        from PIL import Image as _Image
        return _Image.fromarray(arr)
    except Exception:  # noqa: BLE001 - masking is best-effort
        return img


def label_pill_rect(bbox, spec_x, pad=4):
    """Pill rect for a label spec: RIGHT edge pinned to spec_x + 4.

    Specs in a printed list share one spec_x (ctrlf_label_slots),
    and text is drawn anchor="se" (grows right-to-left), so pill
    right sides share one pixel column regardless of text width
    or the ★ prefix (Pierre 2026-12-20, video c012). Pinning to
    spec_x instead of bbox x1 removes glyph-bearing wobble."""
    x0, y0, _x1, y1 = bbox
    return (x0 - pad, y0 - 1, spec_x + pad, y1 + 1)


def clamp_pill_left(left, width, screen_width, margin=2):
    """Clamp a pill's left edge fully on-screen (Pierre 2026-12-21:
    Ritual pills clipped at the left edge on ultrawide). Pure."""
    if not screen_width or width >= screen_width - 2 * margin:
        return margin
    return min(max(left, margin), screen_width - width - margin)


def label_specs(slot_results, rates, highlight_best=False):
    """Pure layout: [(x, y, text, color)] anchored bottom-right of slot.

    Per-stack total, Pierre's price rule via format_price. Color:
    >= 1 div gold, >= 1 chaos white, else muted. Unpriced slots get
    no label. Kept pure so the annotated-screenshot test can render
    the exact same specs with PIL. highlight_best (reward windows):
    the most valuable slot's label gets a ★ prefix + gold, so the
    best pick is obvious at a glance."""
    priced = [s for s in slot_results
              if s.get("rect") and s.get("unit_value") is not None
              # Scenery false slots can sit partly off-screen
              # (x<0): their pill clips at the left edge and
              # duplicates the real item's pill (Ritual video
              # 5420f9f 2026-12-21). Real slots are on-screen.
              and s["rect"][0] >= 0 and s["rect"][1] >= 0]
    best_idx = max(range(len(priced)),
                   key=lambda i: priced[i]["total"], default=None) \
        if highlight_best else None
    specs = []
    for i, s in enumerate(priced):
        total = s["total"]
        is_best = i == best_idx and total > 0
        if highlight_best and not is_best:
            # Reward/printed: ONLY the starred best pick is gold
            # (video82: 2.52 div runner-up also gold beside the
            # 3.03 div star). Other rows keep normal tiers.
            color = ("#ffffff" if total * rates.get("chaos", 0) >= 1
                     else "#b8ab90")
        elif total >= 1:
            color = "#ffd75e"
        elif total * rates.get("chaos", 0) >= 1:
            color = "#ffffff"
        else:
            color = "#b8ab90"
        text = format_price(total, rates)
        if is_best:
            text = "★ " + text
            color = "#ffd75e"
        x, y, w, h = s["rect"]
        if s.get("align") == "left":
            # Printed list (Runeshape): pill LEFT edge pinned to
            # the shared column right of the text, text grows
            # rightward — never back over the row text (Pierre
            # 2026-12-21: right-aligned pills hid "Orb." etc).
            spec = (x, y + h - 2, text, color, 13, "left")
        else:
            spec = (x + w - 2, y + h - 2, text, color)
            if s.get("source") == "name":
                spec += (13,)  # printed rows: bigger, not tiny/clipped
        specs.append(spec)
    return specs


def total_pill_specs(entries, img_size, rates):
    """Pure layout for total-worth pills: [(x, y, text, style)].

    entries: [(label, result_or_None, (fallback_x_frac,
    fallback_y_frac)[, placement])]. Placement "stash": pill
    centered just below the stash tab panel's yellow bottom
    border (~0.70 of height, image-44aa7ba7), same spot for
    every tab, clear of the highlight-search text and the
    life orb bottom-left
    (the old below-lowest-slot anchor landed on the life bar
    on the Unique tab). Default placement "below": pill
    centered at the bottom of its panel, x = center of the
    scanned slots' bounding box, y = below the lowest slot;
    style None
    (draw() uses the big font, box sized to the text, y = text
    bottom anchor). Placement "gold" (inventory): pill right of
    the gold counter under the inventory grid, so it never covers
    inventory slots — fixed anchor measured at 3440x1440 (grid
    left = width-867, gold counter ~140px wide), scaled by
    height. Its style is (font_size, box_height): the box is
    EXACTLY the gold counter box's height (Pierre, 2026-12-19:
    same box size as the gold), y = box center on the gold row.
    With no slots (empty tab / panel not detected) the fallback
    fraction of the screen is used for "below".
    Text uses Pierre's price rule via format_price."""
    width, height = img_size
    scale = height / 1440
    specs = []
    for entry in entries:
        label, result, (fx, fy) = entry[:3]
        placement = entry[3] if len(entry) > 3 else "below"
        total = result["total_value"] if result else 0.0
        text = f"{label}: {format_total_price(total, rates)}"
        style = None
        if placement == "stash":
            # Fixed anchor near the tab panel's yellow bottom
            # border (~0.70*height, image-44aa7ba7): pill bottom
            # at 0.725*height sits just below that line in the
            # empty dark strip, clear of the highlight-search
            # text below (0.832 hid it) and the life orb.
            # Slots/tab type must not move it.
            x = 0.304 * height
            y = 0.725 * height
        elif placement == "gold":
            # Pill right of the gold counter, below the grid —
            # center width-467*scale: at width-607 the pill's
            # left edge covered the gold amount's last digits
            # (image-44aa7ba7, 1,334,07x hidden).
            # box the same height as the gold counter box.
            # Measured on Pierre's full-res screenshot
            # (image-509b9dac.jpg, 3439x1439): gold box border
            # top y=1157, bottom y=1196 -> 40px tall, center
            # y=1176.5; gold digits y=1166..1184. The old pill
            # (16pt bold, text-sized box, 2px border) read bigger
            # than the gold box, so: fixed 40px box height,
            # 15pt font to fit inside it, 1px border in draw(),
            # y = box center (1176.5) so top/bottom align with
            # the gold box. Tk rectangles are inclusive: a
            # 40px-tall box spanning y=1157..1196 has center
            # 1176.5 and coordinate span 39 — using center 1177
            # with span 40 drew 1157..1197, bottom 1px low
            # (Pierre, 2026-12-19). NOTE: styled specs anchor
            # at the CENTER
            # in draw(); unstyled keep the old text-bottom anchor.
            x = width - 467 * scale
            y = 1176.5 * scale
            style = (max(9, round(15 * scale)), 39 * scale)
        else:
            rects = []
            if result:
                rects = [s["rect"] for s in result.get("slots", [])
                         if s.get("rect")]
                rects += list(result.get("unrecognized_rects", []))
            if rects:
                x = (min(r[0] for r in rects)
                     + max(r[0] + r[2] for r in rects)) / 2
                y = max(r[1] + r[3] for r in rects) + 64 * scale
            else:
                x, y = width * fx, height * fy
        x = min(max(x, 90), width - 90)
        y = min(max(y, 40), height - 12)
        specs.append((int(x), y if style else int(y), text, style))
    return specs

def merge_scan_matches(ocr_matches, icon_matches):
    """Merge Ctrl+F's two passes into one value-sorted list.

    OCR name matches and icon matches can both see the same item
    (e.g. a hovered reward: tooltip name + icon). Dedupe by name
    across sources — but a printed OCR row is authoritative and
    is NEVER replaced by an icon match: a low-value row (Lesser
    Jeweller's Orb, 0.06 ex, image-ea6cf05e) loses to any icon
    false-match with a bigger total, and if that icon rect sits
    in the right inventory region ctrlf_label_slots then drops
    it, so the row's pill vanishes entirely. Icon entries only
    add names OCR didn't print. Also NOT deduped
    within the OCR pass: identical items on separate printed rows
    (Runeshape list) each keep their pill (video 4ca617...).
    Unpriced icon matches (unit_value None) are kept, sorted last.
    Pure — unit tested."""
    merged: list[dict] = []
    for source, matches in (("name", ocr_matches),
                            ("icon", icon_matches)):
        for m in matches or []:
            entry = {"name": m["name"], "count": m["count"],
                     "unit_value": m["unit_value"],
                     "total": m["total"], "source": source,
                     "rect": m.get("rect")}
            for i, prev in enumerate(merged):
                if prev["name"] != entry["name"]:
                    continue
                if prev["source"] == source == "name":
                    # Same printed list: only the same row dedupes.
                    ra, rb = prev.get("rect"), entry.get("rect")
                    if ra and rb and abs(
                            (ra[1] + ra[3] / 2)
                            - (rb[1] + rb[3] / 2)) > max(
                                18.0, 0.6 * min(ra[3], rb[3])):
                        continue  # separate row, keep both
                if prev["source"] == "name" and source == "icon":
                    pass  # printed row wins; icon must not steal it
                elif entry["total"] > prev["total"]:
                    merged[i] = entry
                break
            else:
                merged.append(entry)
    return sorted(merged, key=lambda m: -m["total"])


def ocr_join_timeout(icon_match_count):
    """Seconds to wait for Ctrl+F OCR after the icon pass.

    A real reward grid yields many icon matches — OCR is redundant,
    cap the wait at 1.2s for speed. With 0-2 icon matches it may be
    a printed panel (Runeshape) plus a false icon match: discarding
    late OCR left that false pill above/outside the panel
    (image-0991582a Divine Orb), so wait for OCR properly."""
    return 1.2 if icon_match_count >= 3 else None


def printed_panel_detected(matches, img_width):
    """True if OCR matches look like a left-panel printed list
    (Runeshape Combinations): >=2 priced rows starting in the left
    ~32% with right-aligned text (rights within 200px — the panel
    right-aligns reward names). A lone ground label on the left of
    a map does not count, so map Ctrl+F pays no retry."""
    rows = [m for m in matches or [] if m.get("rect")
            and m["rect"][0] < img_width * 0.20
            and img_width * 0.16 <= m["rect"][0] + m["rect"][2]
            <= img_width * 0.24]
    if len(rows) < 3:
        # Centered Essence monster panel (1080p): text x~0.21w,
        # rights ~0.34w — outside the left-book bounds, so the
        # icon pass ran and duplicated pills in the world
        # (image-87e6509d, twin 4.0 ex). >=3 right-aligned rows
        # in the left-center zone is a printed panel too.
        rows = [m for m in matches or [] if m.get("rect")
                and m["rect"][0] < img_width * 0.35
                and img_width * 0.24 < m["rect"][0] + m["rect"][2]
                <= img_width * 0.45]
        if len(rows) >= 3:
            pass
        else:
            rows = [m for m in matches or [] if m.get("rect")
                    and m["rect"][0] < img_width * 0.20
                    and img_width * 0.16 <= m["rect"][0] + m["rect"][2]
                    <= img_width * 0.24]
    rights = [m["rect"][0] + m["rect"][2] for m in rows]
    # 1-2 row books (fe24 Farrul, e300 Vorana+Greater Exalted):
    # right-aligned at the book's right edge (~0.21w) is enough;
    # requiring >=3 sent them to stash/scenery (false 3.7 div).
    return bool(rights) and max(rights) - min(rights) <= 200


def should_skip_reward_icon(matches, img_width):
    """Printed panel (even 1-2 rows): icon geometry is pure
    delay/false matches (video82/e300/fe24)."""
    return bool(matches) and printed_panel_detected(matches, img_width)


def should_ocr_retry(ocr_match_count, first_pass_seconds=None,
                     printed_panel=False, left_match=False):
    """Left-panel OCR retry gate. Retry when the first pass found
    no printed names, a printed list, or even ONE left-panel row
    (a partial read of a printed list: 1 of 3 Runeshape rows).
    NO slow-first-pass veto (video 81a4f854, 2026-12-20: repeated
    Ctrl+F on a static 3-row Runeshape panel priced nothing and
    fell back to a false stash total, then suddenly worked —
    a first pass slowed past 2.5s by the parallel icon pass
    skipped the only recovery). The retry is bounded crops in
    parallel with / after cancelling the icon pass, so a slow
    machine pays seconds, not a wrong answer. first_pass_seconds
    kept for call-site compatibility."""
    return ocr_match_count == 0 or printed_panel or left_match


def stash_fallback_plausible(stash_slots, img_width, img_height,
                             inventory_present=False):
    """True if reward-empty -> stash fallback is believable.

    The stash probe also fires on scenery (video 81a4f854:
    12-17 slots from fire right of the Runeshape panel and the
    life-orb area, x>760 or y>1036 at 3440x1440); falling back
    on those drew a false "Stash: 0.12 ex" total with no row
    pills, masking the OCR miss. A real stash tab has slots
    INSIDE the panel box (x < 0.20w, y < 0.72h) or the inventory
    panel open beside it. Pure — unit tested."""
    if inventory_present:
        return True
    inside = [r for r in stash_slots or []
              if r[0] < img_width * 0.20 and r[1] < img_height * 0.72]
    return len(inside) >= 6


def use_icon_result(ocr_match_count, icon_match_count):
    """Keep icon matches unless OCR found a printed panel and the
    icon pass only produced sparse (<=2, likely false) matches —
    those stole/misplaced pills on Runeshape. A real reward grid
    (>=3 icon matches) is always kept, OCR hit or not."""
    return ocr_match_count == 0 or icon_match_count >= 3


def _printed_anchor(cluster_rights, s, img_width, img_height, names=()):
    """Pill left column inside the book, clear of row text.

    Base on the MEDIAN text-right: one stretched OCR rect
    (grouped line incl. trailing padding) pushed the column
    to/past the book's right edge (~0.30w at 1080p, pills
    clipped-looking at the edge, video 471a19fa 2026-12-21).
    Left-panel clusters (median right <=0.32w) cap at 0.29w
    on 16:9 — inside the book, still right of text (~0.28w
    max observed). Centered panels (Essence, median right
    >0.32w) keep their own anchor right of their text."""
    rights = sorted(cluster_rights)
    # Essence monster panel: names are CENTRED, longest ends
    # ~0.30w at 1080p; the Runeshape book cap (0.29w) dragged
    # pills left over the text ends (video b398537 2026-12-21).
    # Anchor right of the longest row instead, no cap.
    if names and sum("Essence of" in n for n in names) * 2 >= len(names):
        return rights[-1] + 16 * s
    median = rights[len(rights) // 2]
    anchor = median + 28 * s
    if img_height and img_width / img_height < 2.2 \
            and median <= img_width * 0.36:
        # Inside book when text ends in book zone; stretched
        # single rect (right 669) still capped detached limit.
        cap = 0.29 if median <= img_width * 0.32 else 0.34
        anchor = min(anchor, img_width * cap)
    return anchor


def ctrlf_label_slots(matches, icon_slots, img_width, img_height=None):
    """Slots to label for Ctrl+F: OCR printed-name pills + icon labels.

    Printed rows (Runeshape Combinations) are authoritative for their
    name — an icon false-match of the same name elsewhere must not
    steal/move its pill. Anything starting in the right inventory
    region (>72% width, same bound as REWARD_REGION) is ignored:
    inventory is stash-scan territory, Ctrl+F stars the reward panel.
    OCR pills in one printed list share ONE x column: anchor =
    max text-right + 36, capped inside panel (Pierre 2026-12-20,
    image-fe6652d4: Chaos pill right edge ~812 vs Exalted ~874
    because each anchored off its own OCR line end). Rows whose
    text-rights differ by >160px are separate lists/panels and
    keep separate columns. Pure — tested."""
    limit = img_width * 0.72
    if img_height and img_width / img_height < 2.2:
        # 16:9: inventory panel starts ~w-867s (0.65w at 1080p),
        # inside the old 0.72w bound — inventory items matched as
        # rewards and stole the star (Ritual 1080p, 2026-12-21).
        limit = min(limit, img_width - 880 * (img_height / 1440.0))
    # Printed-panel geometry was tuned at 1440p; scale every
    # offset by capture height (1080p: s=0.75). Unscaled, the
    # +104 anchor pushed pills outside the Runeshape book and
    # the +22 row shift dropped them a row low (Pierre
    # 2026-12-21, 1920x1080 screenshot). On 16:9 the book's
    # right edge sits ~0.30 of width, so also cap the anchor
    # inside it; ultrawide panels are narrower than the cap.
    s = (img_height / 1440.0) if img_height else 1.0
    cap = min(limit, img_width * 0.31) if img_height and img_width / img_height < 2.2 else limit
    # Centered panels (Essence monster, text rights ~0.35w at
    # 1080p) are NOT left panels: capping their anchor at 0.31w
    # dragged pills left over the text (Pierre 2026-12-21).
    # Only cap clusters whose text actually ends in the left
    # panel zone; centered text anchors right of its own text.
    slots, ocr_names = [], set()
    printed = [m for m in matches or []
               if m.get("source") == "name" and m.get("rect")
               and m["rect"][0] < limit]
    if should_skip_reward_icon(printed, img_width):
        # A priced printed row must never lose its pill to the
        # right-region bound (grouped OCR rect stretched right);
        # its anchor is capped at the limit below anyway.
        printed = [m for m in matches or []
                   if m.get("source") == "name" and m.get("rect")]
    # Pill LEFT edges share one column just right of the longest
    # row text (Pierre 2026-12-21, Runeshape image-e55d215f /
    # b77f3998): right-aligned pills grew back over the text.
    # Pills may extend past the book edge — text stays readable.
    anchors = {}
    cluster, cluster_max = [], None
    for m in sorted(printed, key=lambda m: m["rect"][0] + m["rect"][2]):
        right = m["rect"][0] + m["rect"][2]
        if cluster and right - cluster_max > 160 * s:
            for c in cluster:
                anchors[id(c)] = _printed_anchor(
                    [m2["rect"][0] + m2["rect"][2] for m2 in cluster],
                    s, img_width, img_height,
                    [m2["name"] for m2 in cluster])
            cluster, cluster_max = [], None
        cluster.append(m)
        cluster_max = right if cluster_max is None else max(cluster_max,
                                                            right)
    for c in cluster:
        anchors[id(c)] = _printed_anchor(
            [m2["rect"][0] + m2["rect"][2] for m2 in cluster],
            s, img_width, img_height,
            [m2["name"] for m2 in cluster])
    for m in printed:
        x, y, w, h = m["rect"]
        ocr_names.add(m["name"])
        # Vertically centred on the text row. Measured on video
        # c012 (1716x720 = half of 3440x1440): pill centres sat
        # ~6.5 video px = 13 real px ABOVE the glyph centres
        # (Chaos/Exalted/Divine rows alike) with spec y =
        # centre + 9 — the drawn pill is ~28px tall (11pt bold
        # bbox + padding), so its centre lands above the anchor,
        # and the OCR word box centre sits above the glyphs.
        # Shift down 13: spec y = centre + 22.
        slots.append({**m, "align": "left",
                      "rect": (anchors[id(m)],
                               y + h / 2 + 2 * s, 0, 22 * s)})
    if should_skip_reward_icon(printed, img_width):
        # Printed panel is authoritative: world icon false-matches
        # must not draw or steal the best-pick star (9d42: false
        # starred 3.71 div in scenery, Fenumus rows unstarred).
        return slots
    for s in icon_slots or []:
        if s.get("name") in ocr_names:
            continue
        if s.get("rect") and s["rect"][0] >= limit:
            continue
        # Overlapping icon matches (two names on one shield at
        # 1080p Ritual) draw stacked pills: keep the higher total.
        dup = None
        for prev in slots:
            if prev.get("source") == "name" or not prev.get("rect") \
                    or not s.get("rect"):
                continue
            ax, ay, aw, ah = prev["rect"]; bx, by, bw, bh = s["rect"]
            ix = max(0, min(ax + aw, bx + bw) - max(ax, bx))
            iy = max(0, min(ay + ah, by + bh) - max(ay, by))
            if ix * iy > 0.3 * min(aw * ah, bw * bh):
                dup = prev; break
        if dup is not None:
            if (s.get("total") or 0) > (dup.get("total") or 0):
                slots[slots.index(dup)] = s
            continue
        slots.append(s)
    return slots



class _SkipIconPass(Exception):
    pass


def inventory_slots_aligned(slots, img_width, img_height):
    """Count generic inventory-region slots that snap to the fixed
    12x5 inventory grid (anchor x = w-21s-12*70.5s, y = 786s,
    pitch 70.5s, s = h/1440; within 12s px). World scenery in the
    inventory region yields dozens of navy-component "slots"
    scattered off-grid (video c7b7: 62 slots, 4 aligned) and must
    not classify as inventory-only; a real panel's generic slots
    sit on the grid. Pure — unit tested."""
    if not slots or not img_width or not img_height:
        return 0
    s = img_height / 1440.0
    pitch = 70.5 * s
    x0 = img_width - 21 * s - 12 * pitch
    y0 = 786 * s
    tol = 12 * s
    n = 0
    for r in slots:
        dx = (r[0] - x0) % pitch
        dy = (r[1] - y0) % pitch
        if min(dx, pitch - dx) <= tol and min(dy, pitch - dy) <= tol:
            n += 1
    return n

def stash_result_suspicious(slots, img_width):
    """True if a "stash" result looks like a reward window
    misclassified by scenery slots (Ritual Favours + inventory
    open + fire scenery left of the panel, video 5420f9f
    2026-12-21: duplicate pills clipped at x<0, "Stash:" total
    in reward). Priced rect off-screen, or same name priced
    twice with one rect in the flush-left scenery strip and
    the other far right, cannot be a real stash tab. Pure."""
    priced = [s for s in slots or []
              if s.get("rect") and s.get("unit_value") is not None]
    if any(s["rect"][0] < 0 or s["rect"][1] < 0 for s in priced):
        return True
    by_name = {}
    for s in priced:
        by_name.setdefault(s.get("name"), []).append(s["rect"][0])
    return any(len(xs) > 1 and min(xs) < img_width * 0.03
               and max(xs) - min(xs) > img_width * 0.08
               for xs in by_name.values())


def classify_smart_scan(stash_slots, inventory_present, img_width,
                        inventory_slots=0, img_height=None):
    """'stash' or 'reward' from cheap probes on the one screenshot.

    Stash signature: many occupied slots in the left stash region
    starting near the left edge (stash panel is flush left; reward
    windows sit inset/centred) AND the fixed inventory panel open
    on the right — opening the stash always opens inventory too.
    A dense left-edge grid alone (>=12 slots, >=3 rows) also counts
    (inventory probe can miss at odd UI scales). Everything else —
    reward grids, printed-name panels, trade window, ground labels
    — goes to the reward/printed pass. Pure — unit tested.
    Misclassification is not fatal: smart scan falls back to the
    other pass on the same screenshot when the first finds nothing.
    Known limit: a vendor window with inventory open can look like
    a stash (left grid + inventory) — it then gets stash-style
    labels + totals instead of a starred best pick."""
    if stash_slots is None or not img_width:
        return "reward"
    slots = list(stash_slots)
    if slots:
        x_min = min(r[0] for r in slots) / img_width
        rows = len({round(r[1] / max(1, r[3])) for r in slots})
        if len(slots) >= 6 and inventory_present and x_min <= 0.07:
            return "stash"
        # Sparse special tab (Fragment, Pierre 2026-12-21): only
        # ONE occupied slot (50 Breach Splinters) + false bottom
        # slots, inventory open -> fell to reward, which priced
        # the inventory but never the splinters or stash total.
        # A flush-left slot inside the panel box with inventory
        # open is a stash tab however sparse; reward grids are
        # inset (Favours xmin ~0.10w+) and printed panels have
        # no inventory. Inventory-only false slots landing here
        # still price via the stash worker's inventory pass.
        _h = img_height or img_width * 9 / 16
        if inventory_present and len(slots) < 6 and any(
                r[0] <= img_width * 0.07 and r[1] < _h * 0.75
                for r in slots):
            return "stash"
        if len(slots) >= 12 and rows >= 3 and x_min <= 0.05:
            return "stash"
    # Inventory only (Pierre 2026-12-20: Ctrl+F with just the
    # inventory open burned 3-4s in reward geometries, no labels;
    # stash probe saw 1-2 false slots, fixed-anchor inventory
    # probe missed). Generic inventory-region slots >=3 with an
    # (almost) empty stash probe = inventory panel alone: price
    # the inventory directly. A reward/vendor/trade window puts
    # >=3 slots in the stash probe, so it never lands here.
    if len(slots) <= 2 and (inventory_slots >= 3
                            or inventory_present):
        return "inventory"
    return "reward"


def clipboard_sequence():
    """Windows' clipboard change counter, or None where unavailable."""
    try:
        return ctypes.windll.user32.GetClipboardSequenceNumber() or None
    except AttributeError:
        return None


def _set_dpi_awareness():
    """Per-monitor DPI awareness BEFORE any Tk window exists.

    Without it, on a scaled display tkinter coordinates are virtualized
    (e.g. 2752x1152 at 125%) while screenshots/slot rects are physical
    pixels (3440x1440) — label pills land off-slot or off-screen and
    the fullscreen label window doesn't cover the game. Pierre's
    labels printed "shown 3440x1440" but were invisible (2026-12-19)."""
    try:
        import ctypes
        try:
            # PROCESS_PER_MONITOR_DPI_AWARE = 2 (Win 8.1+)
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
            print("[labels] DPI awareness: per-monitor")
            return
        except Exception:
            pass
        ctypes.windll.user32.SetProcessDPIAware()
        print("[labels] DPI awareness: system")
    except Exception as e:  # noqa: BLE001 - non-Windows / old Windows
        print(f"[labels] DPI awareness not set: {e!r}")


class LabelOverlay:
    """Transparent click-through fullscreen canvas for slot labels.

    Windows: magenta color-key transparency + WS_EX_TRANSPARENT /
    WS_EX_NOACTIVATE via ctypes so labels never block clicks or steal
    focus from the game. The window is created lazily at first draw
    and mapped BEFORE items are drawn: creating it withdrawn at
    startup and applying click-through styles to an unmapped window
    left it invisible on Pierre's PC (2026-12-19) even though the
    console said "label window shown"."""

    KEY = "#ff00ff"  # transparency color key (never used in labels)

    def __init__(self, root):
        self.root = root
        self.win = None
        self.canvas = None
        self.pill_rects = []   # capture coords, for masking
        self._gen = 0
        self._geom = None

    def _ensure_window(self):
        if self.win is not None:
            return
        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        ox, oy, ow, oh = capture_origin()
        win.geometry(f"{ow or win.winfo_screenwidth()}x"
                     f"{oh or win.winfo_screenheight()}+{ox}+{oy}")
        self.canvas = tk.Canvas(win, bg=self.KEY, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.win = win
        # Map first, THEN color-key + click-through: attributes and
        # ex-styles applied to a withdrawn window don't reliably stick.
        win.deiconify()
        win.update_idletasks()
        try:
            win.attributes("-transparentcolor", self.KEY)
        except tk.TclError as e:
            print(f"[labels] transparentcolor failed: {e!r}")
        self._click_through()
        print(f"[labels] window created: screen "
              f"{win.winfo_screenwidth()}x{win.winfo_screenheight()}, "
              f"tk scaling={win.tk.call('tk', 'scaling')}")

    def _hwnd(self):
        import ctypes
        hwnd = self.win.winfo_id()
        parent = ctypes.windll.user32.GetParent(hwnd)
        return parent or hwnd

    def _click_through(self):
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            hwnd = self._hwnd()
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x00080000
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_NOACTIVATE = 0x08000000
            # 64-bit correct: SetWindowLongW truncates the pointer-sized
            # value; use the Ptr variant with explicit signatures.
            user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
            user32.GetWindowLongPtrW.argtypes = [wintypes.HWND,
                                                 ctypes.c_int]
            user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
            user32.SetWindowLongPtrW.argtypes = [wintypes.HWND,
                                                 ctypes.c_int,
                                                 ctypes.c_ssize_t]
            style = user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongPtrW(
                hwnd, GWL_EXSTYLE,
                style | WS_EX_LAYERED | WS_EX_TRANSPARENT
                | WS_EX_NOACTIVATE)
            # Force topmost in the Win32 z-order too (tk -topmost alone
            # can lose to a borderless-fullscreen game).
            HWND_TOPMOST = -1
            SWP_NOMOVE, SWP_NOSIZE, SWP_NOACTIVATE = 0x2, 0x1, 0x10
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        except Exception as e:  # noqa: BLE001 - labels still work
            print(f"[labels] click-through setup failed: {e!r} "
                  "(labels still draw; Esc hides them)")

    def draw(self, specs, unrecognized_rects=(), totals=()):
        print(f"[labels] drawing {len(specs)} price labels; "
              f"first specs: {specs[:3]}")
        try:
            self._ensure_window()
            ox, oy, ow, oh = capture_origin()
            geom = (f"{ow or self.win.winfo_screenwidth()}x"
                    f"{oh or self.win.winfo_screenheight()}+{ox}+{oy}")
            # Atomic swap (flicker, Pierre 2026-12-21): when the
            # window is already up at the same geometry, touch
            # nothing but canvas items — build the new pills
            # under a fresh tag, then delete the old tag. No
            # geometry/deiconify/transparentcolor reapply, no
            # blank frame between old and new pills.
            if geom != self._geom or not self.win.winfo_viewable():
                self.win.geometry(geom)
                self.win.deiconify()
                self.win.update_idletasks()
                try:
                    self.win.attributes("-transparentcolor", self.KEY)
                except tk.TclError:
                    pass
                self._geom = geom
            c = self.canvas
            self._gen += 1
            tag = f"gen{self._gen}"
            rects = []
            # Pill font/padding scale with capture height (Pierre
            # 2026-12-21: pills too big at 1080p). 1440p = 1.0.
            scale = min(1.0, max(0.6, (oh or 1440) / 1440))
            font = ("Segoe UI", max(8, round(11 * scale)), "bold")
            for spec in specs:
                x, y, text, color = spec[:4]
                sfont = ("Segoe UI", max(8, round(spec[4] * scale)),
                         "bold") if len(spec) > 4 else font
                left = len(spec) > 5 and spec[5] == "left"
                tid = c.create_text(x, y, text=text, font=sfont,
                                    anchor="sw" if left else "se",
                                    fill=color, tags=(tag,))
                bbox = c.bbox(tid)
                if bbox:
                    pad = max(2, round(4 * scale))
                    pr = ((x - pad, bbox[1] - 1, bbox[2] + pad,
                           bbox[3] + 1) if left else
                          label_pill_rect(bbox, x, pad=pad))
                    dx = clamp_pill_left(pr[0], pr[2] - pr[0],
                                         ow) - pr[0]
                    if dx:
                        c.move(tid, dx, 0)
                        pr = (pr[0] + dx, pr[1], pr[2] + dx, pr[3])
                    pill = c.create_rectangle(
                        *pr, fill="#14100c", outline="#c8a24a",
                        width=1, tags=(tag,))
                    c.tag_lower(pill, tid)
                    rects.append(pr)
            for x, y, w, h in unrecognized_rects:
                c.create_text(x + w - 4, y + h - 2, text="?",
                              font=font, anchor="se", fill="#8a7f68",
                              tags=(tag,))
            # Total-worth pills: bigger, gold text — the Ctrl+F
            # headline numbers. Unstyled: 16pt, box sized to the
            # text, (x, y) = text bottom anchor. Styled
            # (font_size, box_height) — the inventory pill beside
            # the gold counter: (x, y) = box CENTER, box exactly
            # box_height tall (same height as the gold counter
            # box), 1px border like the gold box, font sized to
            # fit inside it.
            total_font = ("Segoe UI", max(10, round(16 * scale)), "bold")
            for spec in totals:
                x, y, text = spec[:3]
                style = spec[3] if len(spec) > 3 else None
                if style:
                    font_size, box_h = style
                    tid = c.create_text(
                        x, y, text=text, anchor="center",
                        font=("Segoe UI", font_size, "bold"),
                        fill="#ffd75e", tags=(tag,))
                    bbox = c.bbox(tid)
                    if bbox:
                        x0, _y0, x1, _y1 = bbox
                        pr = (x0 - round(8 * scale), y - box_h / 2,
                              x1 + round(8 * scale), y + box_h / 2)
                        dx = clamp_pill_left(pr[0], pr[2] - pr[0],
                                             ow) - pr[0]
                        if dx:
                            c.move(tid, dx, 0)
                            pr = (pr[0] + dx, pr[1],
                                  pr[2] + dx, pr[3])
                        pill = c.create_rectangle(
                            *pr, fill="#14100c", outline="#c8a24a",
                            width=1, tags=(tag,))
                        c.tag_lower(pill, tid)
                        rects.append(pr)
                    continue
                tid = c.create_text(x, y, text=text, font=total_font,
                                    anchor="s", fill="#ffd75e",
                                    tags=(tag,))
                bbox = c.bbox(tid)
                if bbox:
                    x0, y0, x1, y1 = bbox
                    pr = (x0 - round(10 * scale),
                          y0 - round(4 * scale),
                          x1 + round(10 * scale),
                          y1 + round(4 * scale))
                    pill = c.create_rectangle(
                        *pr, fill="#14100c", outline="#c8a24a",
                        width=2, tags=(tag,))
                    c.tag_lower(pill, tid)
                    rects.append(pr)
            # Swap: new pills already drawn above old ones; now
            # remove every older generation in one call.
            for item in c.find_all():
                if tag not in c.gettags(item):
                    c.delete(item)
            self.pill_rects = rects
            self.win.lift()
            self.win.attributes("-topmost", True)
            self._click_through()
            print("[labels] label window shown "
                  f"({self.win.winfo_width()}x"
                  f"{self.win.winfo_height()} at "
                  f"{self.win.winfo_x()},{self.win.winfo_y()}, "
                  f"canvas {c.winfo_width()}x{c.winfo_height()}, "
                  f"items={len(c.find_all())}, "
                  f"viewable={self.win.winfo_viewable()})")
        except Exception as e:  # noqa: BLE001 - panel still works
            print(f"[labels] FAILED to draw labels: {e!r}")

    def hide(self):
        self.pill_rects = []
        self._geom = None
        if self.win is not None:
            self.canvas.delete("all")
            self.win.withdraw()


class LootTracker:
    """Session + per-map log of items Pierre price-checked.

    Deliberately NOT automatic drop detection (constant OCR is
    ToS-gray and unreliable): items land here via Ctrl+E price
    checks. Shift+F11 (or the panel button) closes the current
    map and starts the next, so div/hour and per-map totals are
    real. Ctrl+F scans stay display-only (logging whole
    stash/inventory scans would double-count)."""

    def __init__(self, path=None):
        self.path = path or LOOT_PATH
        self.entries: list[dict] = []
        self.session_start = time.time()
        self.maps: list[dict] = []        # closed maps
        self.map_start = self.session_start
        self.current_map = 1
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                self.entries = data.get("entries", [])
                self.session_start = data.get(
                    "session_start", self.session_start)
                self.maps = data.get("maps", [])
                self.map_start = data.get("map_start", self.map_start)
                self.current_map = data.get(
                    "current_map", len(self.maps) + 1)
            except (OSError, json.JSONDecodeError):
                pass

    def add(self, name: str, divine_value: float,
            source: str = "price-check"):
        self.entries.append({"name": name, "divine": divine_value,
                             "time": time.time(), "source": source,
                             "map": self.current_map})
        self._save()

    def new_map(self, now: float | None = None) -> dict:
        """Close current map, start the next. Returns closed map."""
        now = now or time.time()
        closed = {"map": self.current_map, "start": self.map_start,
                  "end": now, "seconds": max(0.0, now - self.map_start),
                  "items": len(self.map_entries),
                  "divine": self.map_total_divine}
        self.maps.append(closed)
        self.current_map += 1
        self.map_start = now
        self._save()
        return closed

    def reset(self):
        self.entries = []
        self.maps = []
        self.session_start = time.time()
        self.map_start = self.session_start
        self.current_map = 1
        self._save()

    def _save(self):
        self.path.write_text(json.dumps(
            {"session_start": self.session_start,
             "entries": self.entries, "maps": self.maps,
             "map_start": self.map_start,
             "current_map": self.current_map},
            indent=2), encoding="utf-8")

    @property
    def total_divine(self) -> float:
        return sum(e["divine"] for e in self.entries)

    @property
    def map_entries(self) -> list[dict]:
        return [e for e in self.entries
                if e.get("map", 1) == self.current_map]

    @property
    def map_total_divine(self) -> float:
        return sum(e["divine"] for e in self.map_entries)

    def stats(self, now: float | None = None) -> dict:
        now = now or time.time()
        session_secs = max(0.0, now - self.session_start)
        map_secs = max(0.0, now - self.map_start)
        best = max(self.entries, key=lambda e: e["divine"],
                   default=None)
        return {
            "session_seconds": session_secs,
            "div_per_hour": (self.total_divine / (session_secs / 3600)
                             if session_secs >= 60 else None),
            "map_seconds": map_secs,
            "map_div_per_hour": (self.map_total_divine
                                 / (map_secs / 3600)
                                 if map_secs >= 60 else None),
            "maps_completed": len(self.maps),
            "current_map": self.current_map,
            "avg_div_per_map": (sum(m["divine"] for m in self.maps)
                                / len(self.maps) if self.maps else None),
            "best_drop": best,
        }


def _fmt_duration(seconds: float) -> str:
    mins = int(seconds // 60)
    return f"{mins // 60}h{mins % 60:02d}" if mins >= 60 else f"{mins} min"


def loot_lines(loot: LootTracker, rates: dict,
               now: float | None = None,
               hotkeys: dict | None = None) -> list[str]:
    """F11 panel body (pure — unit tested)."""
    st = loot.stats(now)
    def all_units(div):
        return (f"{format_price(div, rates)}  "
                f"({div * rates.get('chaos', 0):.1f} chaos / "
                f"{div * rates.get('exalted', 0):.0f} ex)")
    dph = (f"{st['div_per_hour']:.2f} div/h"
           if st["div_per_hour"] is not None else "div/h: —")
    lines = [
        f"Session {_fmt_duration(st['session_seconds'])}   "
        f"Items {len(loot.entries)}   {dph}",
        f"Total: {all_units(loot.total_divine)}",
        f"Map #{st['current_map']} "
        f"({_fmt_duration(st['map_seconds'])}, "
        f"{len(loot.map_entries)} items): "
        f"{all_units(loot.map_total_divine)}",
        f"Maps done: {st['maps_completed']}"
        + (f"   avg {format_price(st['avg_div_per_map'], rates)}/map"
           if st["avg_div_per_map"] is not None else ""),
    ]
    if st["best_drop"]:
        b = st["best_drop"]
        lines.append(f"Best drop: {b['name']} "
                     f"{format_price(b['divine'], rates)}")
    lines.append("")
    for e in loot.entries[-12:]:
        lines.append(f"[#{e.get('map', 1)}] {e['name']:<34} "
                     f"{format_price(e['divine'], rates):>10}")
    if not loot.entries:
        lines.append("Nothing yet — Ctrl+E items and they land here.")
    lines.append("")
    hk = hotkeys or HOTKEY_DEFAULTS
    lines.append(f"{display_hotkey(hk['hotkey_loot_new_map'])} / button: "
                 f"new map. {display_hotkey(hk['hotkey_hide'])}/click closes.")
    return lines


def exchange_lines(ninja, hotkeys: dict | None = None) -> list[str]:
    """Currency exchange helper body (pure — unit tested):
    live rates, conversions, what 1 div buys, top exchange items,
    best stackables to sell for chaos."""
    rates = ninja.rates
    chaos, ex = rates.get("chaos", 0), rates.get("exalted", 0)
    lines = [f"1 div = {chaos:.1f} chaos = {ex:.0f} ex"
             + (f"   •   1 chaos = {ex / chaos:.1f} ex" if chaos else ""),
             f"10 div = {10 * chaos:.0f} chaos = {10 * ex:.0f} ex   •   "
             f"100 chaos = {100 / chaos:.2f} div" if chaos else "",
             ""]
    currency = ninja.categories.get("Currency", [])
    lines.append("— What 1 div buys —")
    for name, value in currency[:8]:
        if value > 0:
            lines.append(f"{name:<34} x{1 / value:,.0f}   "
                         f"({format_price(value, rates)} each)")
    lines.append("")
    lines.append("— Top exchange items (all categories) —")
    everything = []
    for cat, rows in ninja.categories.items():
        if cat.startswith("Unique") or cat == "PrecursorTablets":
            continue
        everything += [(name, value, cat) for name, value in rows]
    for name, value, cat in sorted(everything, key=lambda r: -r[1])[:12]:
        lines.append(f"{name:<34} {format_price(value, rates):>10}  {cat}")
    lines.append("")
    lines.append("— Best to sell for chaos (0.5–3 chaos each) —")
    sellable = [(n, v) for n, v, _c in everything
                if chaos and 0.5 <= v * chaos <= 3]
    for name, value in sorted(sellable, key=lambda r: -r[1])[:10]:
        lines.append(f"{name:<34} {value * chaos:.1f} chaos each")
    lines.append("")
    lines.append(f"Prices {price_age_text(ninja.fetched_at)} "
                 f"(poe.ninja, refreshes ~hourly upstream; "
                 f"{display_hotkey((hotkeys or HOTKEY_DEFAULTS)['hotkey_refresh_prices'])} revalidates)")
    return lines


class Overlay:
    BG = "#14100c"
    FG = "#e8dcc3"
    ACCENT = "#c8a24a"
    MUTED = "#9a8f78"
    GOOD = "#7fc97f"

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.hotkeys, self._hotkey_problems = sanitize_hotkeys(cfg)
        cfg.update(self.hotkeys)
        self._hotkey_handles = {}
        self._settings_win = None
        self._capture_key = None  # config key being rebound
        self._settings_buttons = {}
        self._settings_status = None
        self.ninja = NinjaClient(cfg["league"], cfg["ninja_ttl_seconds"])
        self.ninja.start_background_refresh()
        self.trade = TradeClient(cfg["league"], cfg.get("poesessid", ""))
        self.loot = LootTracker()
        self.last_trade_url = ""
        self._busy = False
        self._scanning = False
        self._stash_scanning = False
        self._templates = None  # (names, matrix, coarse, metas)
        self._name_index = None  # (fetched_at, index) for Ctrl+F matching
        # Auto-hide state for Ctrl+F results (main thread only,
        # except _auto_hide_armed_at/_panel_bounds reads from the click
        # watcher thread — plain tuple/float reads, safe enough).
        self._auto_hide_token = 0
        self._auto_hide_armed_at = None
        self._auto_hide_after_id = None
        self._panel_bounds = None
        self._click_watcher = None
        # Prewarm in background: prices + cached templates, so the first
        # scan doesn't pay network/template costs. Never downloads icons
        # unprompted — only loads them if a previous scan fetched them.
        threading.Thread(target=self._prewarm, daemon=True).start()

        _set_dpi_awareness()
        self.root = tk.Tk()
        self.root.title("Exalt Eye")
        self.root.overrideredirect(True)          # borderless
        self.root.attributes("-topmost", True)    # over Windowed Fullscreen
        try:
            self.root.attributes("-alpha", float(cfg.get("opacity", 0.92)))
        except tk.TclError:
            pass
        self.root.configure(bg=self.BG)
        self.root.withdraw()  # start hidden; hotkeys show panels

        self.title_lbl = tk.Label(self.root, text="", bg=self.BG, fg=self.ACCENT,
                                  font=("Segoe UI", 13, "bold"), anchor="w")
        self.title_lbl.pack(fill="x", padx=12, pady=(10, 2))
        self.body = tk.Label(self.root, text="", bg=self.BG, fg=self.FG,
                             font=("Consolas", 11), justify="left", anchor="nw")
        self.body.pack(fill="both", expand=True, padx=12, pady=4)

        self.action_row = tk.Frame(self.root, bg=self.BG)
        self.action_row.pack(fill="x", padx=12, pady=(2, 0))
        btn_row = tk.Frame(self.root, bg=self.BG)
        btn_row.pack(fill="x", padx=12, pady=(2, 10))
        self.trade_btn = tk.Button(btn_row, text="Open trade search",
                                   command=self._open_trade, bg="#2a2118",
                                   fg=self.FG, relief="flat", padx=8)
        self.trade_btn.pack(side="left")
        self.close_btn = tk.Button(
            btn_row, text=self._close_btn_text(), command=self.hide,
            bg="#2a2118", fg=self.FG, relief="flat", padx=8)
        self.close_btn.pack(side="right")
        # Drag to move
        for w in (self.root, self.title_lbl, self.body):
            w.bind("<ButtonPress-1>", self._drag_start)
            w.bind("<B1-Motion>", self._drag_move)
        self.labels = LabelOverlay(self.root)
        if auto_hide_settings(cfg)[1]:
            self._click_watcher = GlobalClickWatcher(
                self._on_global_click)
            self._click_watcher.start()


    def _ensure_templates(self, title):
        """Templates with metadata; downloads icons if manifest is
        stale (version bump / weekly refresh). ensure_icons is a
        no-op file check when fresh, so calling it every scan is
        cheap and guarantees new icon sets actually apply."""
        def progress(done, total, note):
            if total:
                self.show(title, f"Downloading icon database… "
                                 f"{done}/{total}\n(one-time, "
                                 "refreshed weekly)")
            else:
                self.show(title, "Fetching icon list from poe.ninja…")
        if (self._templates is not None
                and time.monotonic()
                - getattr(self, "_templates_checked_at", 0) < 60):
            return self._templates
        manifest = ensure_icons(self.cfg["league"], progress)
        self._templates_checked_at = time.monotonic()
        if self._templates is None or \
                len(self._templates[0]) != len(manifest["items"]) or \
                getattr(self, "_templates_version", None) != manifest.get("version"):
            self._templates_version = manifest.get("version")
            self.show(title, "Preparing icon templates…")
            self._templates = load_templates_with_meta(manifest)
            names, _matrix, _coarse, metas = self._templates
            # Build unique/gem matrices now (download/reload path),
            # not mid-scan; also makes parallel stash+inventory safe.
            prewarm_uniques(names, metas)
        return self._templates

    def _prewarm(self):
        # Parallel prewarm: prices, templates+unique matrices, and
        # trade stat patterns are independent — running them in
        # three threads means startup readiness = slowest one
        # (ninja fetch ~2s), not their sum. All background; the
        # window/hotkeys are usable immediately.
        def prices():
            try:
                ninja = self.ninja.prices()
                self.trade.rates = ninja.rates
                self._name_index = (ninja.fetched_at,
                                    build_name_index(ninja.categories))
                print(f"[prices] poe.ninja loaded "
                      f"({price_age_text(ninja.fetched_at)}); "
                      f"1 div = {ninja.rates.get('chaos', 0):.1f} chaos")
            except Exception:  # noqa: BLE001 - first real use retries
                pass
        def templates():
            try:
                manifest = _load_manifest()
                if manifest and _manifest_fresh(manifest,
                                                self.cfg["league"]):
                    self._templates = load_templates_with_meta(manifest)
                    names, _m, _c, metas = self._templates
                    prewarm_uniques(names, metas)
            except Exception:  # noqa: BLE001 - first scan will load
                pass
        def stats():
            try:
                self.trade._load_stats()
            except Exception:  # noqa: BLE001 - first price check retries
                pass
        for fn in (prices, templates, stats):
            threading.Thread(target=fn, daemon=True).start()

    # ------------------------------------------------------------- window
    def _drag_start(self, e):
        self._dx, self._dy = e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y()

    def _drag_move(self, e):
        self.root.geometry(f"+{e.x_root - self._dx}+{e.y_root - self._dy}")
        self._update_panel_bounds()

    def _update_panel_bounds(self):
        try:
            self._panel_bounds = (self.root.winfo_x(),
                                  self.root.winfo_y(),
                                  self.root.winfo_width(),
                                  self.root.winfo_height())
        except Exception:  # noqa: BLE001 - bounds only gate click-hide
            self._panel_bounds = None

    # ---------------------------------------------------------- auto-hide
    def _arm_auto_hide(self):
        """Arm click hide for fresh Ctrl+F results.

        Called on the main thread when final scan results show; a new
        scan re-arms, resetting the grace period (and the opt-in
        timeout timer, when label_timeout_enabled is set)."""
        self._disarm_auto_hide()
        self._auto_hide_armed_at = time.monotonic()
        timeout, _ = auto_hide_settings(self.cfg)
        if timeout > 0:
            token = self._auto_hide_token
            self._auto_hide_after_id = self.root.after(
                int(timeout * 1000),
                lambda: self._auto_hide_expired(token))

    def _disarm_auto_hide(self):
        self._auto_hide_token += 1
        self._auto_hide_armed_at = None
        if self._auto_hide_after_id is not None:
            try:
                self.root.after_cancel(self._auto_hide_after_id)
            except Exception:  # noqa: BLE001 - already fired/gone
                pass
            self._auto_hide_after_id = None

    def _auto_hide_expired(self, token):
        if token == self._auto_hide_token \
                and self._auto_hide_armed_at is not None:
            self.hide()

    def _on_global_click(self, x, y):
        """Click watcher thread: schedule hide on the main thread.

        Panel-internal clicks are excluded so Open trade search /
        Close / drag still work; the grace period covers the click
        that opened the tab/reward window just before the scan."""
        if not should_hide_on_click(time.monotonic(),
                                    self._auto_hide_armed_at, x, y,
                                    self._panel_bounds):
            return
        token = self._auto_hide_token

        def _hide_if_current():
            if token == self._auto_hide_token \
                    and self._auto_hide_armed_at is not None:
                self.hide()
        try:
            self.root.after(0, _hide_if_current)
        except Exception:  # noqa: BLE001 - shutting down
            pass

    def show(self, title: str, body: str, near_mouse: bool = True,
             auto_hide: bool = False, actions=None):
        """Show the panel. auto_hide=True only for final Ctrl+F
        results: arms click-to-hide (+ opt-in timeout timer).
        Any other panel (progress, price check, categories) disarms,
        so a stale scan timer never hides an unrelated panel."""
        def _do():
            self.title_lbl.config(text=f"Exalt Eye — {title}")
            self.body.config(text=body)
            for w in self.action_row.winfo_children():
                w.destroy()
            for label, cmd in (actions or []):
                tk.Button(self.action_row, text=label, command=cmd,
                          bg="#2a2118", fg=self.ACCENT, relief="flat",
                          padx=8).pack(side="left", padx=(0, 6))
            self.root.update_idletasks()
            if near_mouse:
                x = self.root.winfo_pointerx() + 24
                y = self.root.winfo_pointery() + 24
                # Keep on screen (ultrawide-friendly clamp)
                x = min(x, self.root.winfo_screenwidth() - self.root.winfo_width() - 8)
                y = min(y, self.root.winfo_screenheight() - self.root.winfo_height() - 8)
                self.root.geometry(f"+{max(x, 0)}+{max(y, 0)}")
            self.root.deiconify()
            self.root.attributes("-topmost", True)
            self.root.update_idletasks()
            self._update_panel_bounds()
            if auto_hide:
                self._arm_auto_hide()
            else:
                # Labels belong to scan results; an unrelated panel
                # replacing them clears stale labels too.
                self._disarm_auto_hide()
                self.labels.hide()
        self.root.after(0, _do)

    def hide(self):
        if getattr(self, '_settings_win', None) is not None and getattr(self, '_capture_key', None) is None:
            self._close_settings()
        self._disarm_auto_hide()
        self.root.withdraw()
        self.labels.hide()

    def _progress(self, title, text):
        """Scan progress: panel only when show_scan_panel is on.
        Labels-only mode stays silent until results (errors and
        the one-time icon download still use the panel)."""
        if getattr(self, "_defer_scan_results", False):
            return
        if self.cfg.get("show_scan_panel", False):
            self.show(title, text)

    def _show_scan_results(self, specs, unrecognized, totals,
                           panel_title, panel_body):
        """Final Ctrl+F results.

        Default (show_scan_panel off): labels + total pills only,
        no panel window. With the config on, the full panel opens
        too. Either way Esc / click hide everything (timeout only
        if label_timeout_enabled):
        labels-only mode arms the same auto-hide with no panel
        bounds, so any click clears the pills."""
        if getattr(self, "_defer_scan_results", False):
            # Smart scan may retry/fall back on the same screenshot:
            # capture, don't draw intermediate (possibly false)
            # labels; _smart_worker flushes only the final result.
            self._pending_scan_results.append(
                (specs, unrecognized, totals, panel_title, panel_body))
            return
        if self.cfg.get("show_scan_panel", False):
            self.show(panel_title, panel_body, auto_hide=True)
            # After the panel, so its raise can't bury the labels.
            self.root.after(60, lambda: self.labels.draw(
                specs, unrecognized, totals))
            return
        def _do():
            self.root.withdraw()
            self._panel_bounds = None
            self.labels.draw(specs, unrecognized, totals)
            self._arm_auto_hide()
        self.root.after(0, _do)

    def _open_trade(self):
        if self.last_trade_url:
            webbrowser.open(self.last_trade_url)

    # ---------------------------------------------------------- price check
    def _copy_hovered_item(self) -> str:
        """Text the game just copied, or "" if it copied nothing."""
        before = clipboard_sequence()
        # One user-triggered keystroke: the game's own copy-item shortcut.
        keyboard.send("ctrl+c")
        if before is None:
            time.sleep(0.15)  # let the game fill the clipboard
        else:
            # Unchanged = nothing copied; don't price old clipboard text.
            deadline = time.monotonic() + 0.5
            while clipboard_sequence() == before:
                if time.monotonic() >= deadline:
                    return ""
                time.sleep(0.01)
            time.sleep(0.05)  # let the game finish writing
        try:
            return self.root.clipboard_get()
        except tk.TclError:
            return ""

    def price_check(self):
        if self._busy:
            return
        self.last_trade_url = ""
        text = self._copy_hovered_item()
        item = parse_item(text or "")
        if item is None:
            self.show("No item found",
                      "Hover an item in game, then press the hotkey.\n"
                      "(Clipboard didn't contain PoE2 item text.)")
            return
        self.show(item.display_name, "Checking prices…")
        self._busy = True
        threading.Thread(target=self._price_worker, args=(item,),
                         daemon=True).start()

    def _price_worker(self, item):
        try:
            self._check_price(item)
        except Exception as e:  # noqa: BLE001 - show it, don't hang
            self.show(item.display_name, f"Price check failed: {e!r}")
        finally:
            self._busy = False

    def _check_price(self, item):
        lines: list[str] = []
        best_divine: float | None = None
        try:
            ninja = self.ninja.prices()
            self.trade.rates = ninja.rates
            self.trade.prices = ninja
        except TradeUnavailable as e:
            ninja = None
            lines.append(f"poe.ninja unavailable: {e}")

        # 1) Aggregated price by name (currency, uniques, stackables)
        if ninja is not None:
            lookup_name = item.name if item.rarity == "Unique" else item.base_type
            value = ninja.lookup(lookup_name or "")
            if value is not None:
                stack = item.stack_size or 1
                best_divine = value * stack
                per = f"  ({format_price(value, ninja.rates)} each x{stack})" if stack > 1 else ""
                lines.append(f"poe.ninja: {format_price(best_divine, ninja.rates)}{per}")

        # 2) Live trade listings (gear, and uniques for a sanity check)
        if item.rarity in ("Rare", "Magic", "Unique"):
            try:
                result = self.trade.search(
                    item, roll_fraction=float(self.cfg.get("roll_fraction", 0.85)))
                self.last_trade_url = result.search_url
                if result.mods_used < result.mods_total:
                    lines.append(f"Nothing matches all {result.mods_total} mods;"
                                 f" searched the first {result.mods_used} only.")
                if result.listings:
                    med = result.median_divine
                    if med is not None:
                        best_divine = med
                        lines.append(f"Trade median (cheapest {len(result.listings)}"
                                     f" of {result.total}): "
                                     f"{format_price(med, self.trade.rates)}")
                    else:
                        lines.append(f"Trade: {result.total} listings, no median"
                                     " (no exchange rate for the currency):")
                    for lst in result.listings[:5]:
                        lines.append(f"  {lst.amount:g} {lst.currency}"
                                     f"   ({lst.seller})" if lst.seller
                                     else f"  {lst.amount:g} {lst.currency}")
                else:
                    lines.append("Trade: no instant buyout listings matched.")
            except RateLimited as e:
                lines.append(f"Trade API rate-limited — retry in {e.retry_after:.0f}s.")
            except TradeUnavailable as e:
                lines.append(f"Trade API unavailable ({e}).")
                if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                    lines.append("If this persists, add your POESESSID in config.json"
                                 " (see README).")

        if best_divine is not None:
            self.loot.add(item.display_name, best_divine)
            lines.append("")
            lines.append(f"Added to loot session: "
                         f"{format_price(self.loot.total_divine, self.trade.rates)}"
                         f" total, {len(self.loot.entries)} items")
        lines.append(f"\nLeague: {self.cfg['league']}  •  prices "
                     f"{self.ninja.age_text()}")
        self.show(item.display_name, "\n".join(lines))

    # ---------------------------------------------------------- smart scan
    def smart_scan(self):
        """Ctrl+F: one screenshot, auto-detect window.

        Probes the screenshot (stash-region slots + inventory
        panel, see classify_smart_scan), then runs the stash+
        inventory scan or the reward/printed scan. If the chosen
        pass finds nothing, the other runs on the SAME screenshot
        — still one capture per keypress (GGG overlay rules).
        """
        # Old pills STAY on screen during capture+scan and are
        # swapped atomically by draw() — clearing first flickered
        # blank for seconds on every tab switch (Pierre
        # 2026-12-21, video c6497485). Contamination is handled
        # by masking the recorded pill rects out of the capture
        # (mask_pill_rects in _smart_worker). Only the panel
        # hides. Esc/click still hide labels instantly.
        busy = self._scanning or self._stash_scanning
        if not busy:
            self._scanning = True
            self._stash_scanning = True
        def _start():
            self.hide()
            if busy:
                print("[smart] press ignored, scan already running")
                return
            print("[smart] press, scanning (old labels kept)")
            threading.Thread(target=self._smart_worker,
                             daemon=True).start()
        try:
            self.root.after(0, _start)
        except Exception:  # noqa: BLE001 - no Tk loop (tests)
            if busy:
                return
            self.hide()
            threading.Thread(target=self._smart_worker,
                             daemon=True).start()
        return

    # Back-compat names (old hotkey actions / tests).
    def scan_screen(self):
        return self.smart_scan()

    def stash_scan(self):
        return self.smart_scan()

    def _smart_worker(self):
        _t0 = time.monotonic()
        try:
            try:
                img = capture_screen()
            except ScanUnavailable as e:
                self.show("Smart scan unavailable", str(e),
                          auto_hide=True)
                return
            img = mask_pill_rects(
                img, getattr(getattr(self, "labels", None),
                             "pill_rects", []))
            _t_capture = time.monotonic() - _t0
            # Probes + speculative printed-panel OCR in PARALLEL
            # (2026-12-20 speed): sequential detect_slots x3 +
            # OCR variants cost ~1-2s at 3440x1440 before any
            # pricing. Printed OCR is speculative (discarded if
            # inventory open / normal stash) but lets Runeshape
            # skip full-screen OCR + reward geometry entirely.
            def _probe(fn, fallback, label):
                try:
                    return fn()
                except Exception as e:  # noqa: BLE001
                    print(f"[smart] {label} probe failed: {e!r}")
                    return fallback
            with ThreadPoolExecutor(max_workers=4) as pool:
                f_stash = pool.submit(_probe, lambda: detect_slots(img),
                                      [], "stash")
                f_inv = pool.submit(
                    _probe, lambda: bool(detect_inventory_slots(img)),
                    False, "inventory")
                f_invslots = pool.submit(
                    _probe,
                    lambda: detect_slots(img, INVENTORY_REGION,
                                         INVENTORY_GEOMETRY),
                    [], "inventory slots")
                f_printed = pool.submit(
                    _probe,
                    lambda: self._left_panel_printed_matches(
                        img, self.ninja.prices()),
                    None, "printed")
                stash_slots = f_stash.result()
                inventory = f_inv.result()
                inv_slots = f_invslots.result()
                _printed_spec = f_printed.result()
            _t_probe = time.monotonic() - _t0 - _t_capture
            aligned_inv = inventory_slots_aligned(
                inv_slots, img.width, img.height)
            # Generic slots only count as inventory evidence when
            # most of them sit on the fixed grid (world scenery
            # scatters dozens off-grid, video c7b7).
            inv_evidence = aligned_inv if (
                aligned_inv >= 3
                and aligned_inv * 2 >= len(inv_slots)) else 0
            mode = classify_smart_scan(stash_slots, inventory,
                                       img.width,
                                       inventory_slots=inv_evidence,
                                       img_height=img.height)
            print(f"[smart] mode={mode} stash_slots={len(stash_slots)} "
                  f"inventory={inventory} inv_slots={len(inv_slots)} "
                  f"inv_aligned={aligned_inv}")
            # Printed-panel probe BEFORE any stash draw (video82):
            # Runeshape scenery slots classify "stash" (dense left
            # grid, inventory closed), stash drew a false 1-label
            # result, reward retry landed 3s later. A real stash
            # opens inventory too, so only the inventory-absent
            # stash signature is suspicious: OCR the left panel
            # first; >=3 printed rows = reward, stash never runs.
            printed_matches = None
            # Printed rows win over a (possibly false) inventory
            # probe when no stash grid is present: video c7b7
            # Runeshape Fenumus rows were discarded because navy
            # world scenery faked the inventory panel. A real
            # stash (>=6 left slots) keeps the stash pass, whose
            # own printed-name handling covers the Unique tab.
            if _printed_spec and (not inventory
                    or len(stash_slots) < 6):
                printed_matches = _printed_spec
                if should_skip_reward_icon(printed_matches, img.width):
                    print(f"[smart] printed panel detected before "
                          f"stash ({len(printed_matches)} rows), "
                          f"mode=reward")
                    mode = "reward"
                else:
                    printed_matches = None
            # Suppress intermediate labels until the final pass is
            # decided (fallback/retry on same screenshot).
            self._pending_scan_results = []
            self._defer_scan_results = True
            def _flush_final():
                pending = self._pending_scan_results
                self._pending_scan_results = []
                self._defer_scan_results = False
                if pending:
                    self._show_scan_results(*pending[-1])
            def _discard_pending():
                self._pending_scan_results = []
            # Workers return priced-match counts. Empty first pass
            # falls back (existing); SPARSE first pass (1-2 priced
            # despite many probe slots = likely wrong mode) retries
            # the other pass on the SAME screenshot, but the retry
            # only redraws if it prices >=3 — a sparse retry never
            # overwrites the first result with something worse.
            if mode == "inventory":
                priced = self._stash_worker(img, stash_slots,
                                            report_empty=False,
                                            inventory_only=True)
                print(f"[smart] mode=inventory priced={priced}")
                if not priced:
                    print("[smart] inventory pass empty, reward fallback")
                    _discard_pending()
                    self._scan_worker(img)
            elif mode == "stash":
                priced = self._stash_worker(img, stash_slots,
                                            report_empty=False)
                print(f"[smart] mode=stash priced={priced} "
                      f"stash_slots={len(stash_slots)}")
                if not priced:
                    print("[smart] stash pass empty, reward fallback")
                    _discard_pending()
                    self._scan_worker(img)
                elif (priced <= 2 and len(stash_slots) >= 12) or \
                        getattr(self, "_last_stash_suspicious", False):
                    print("[smart] stash pass sparse/suspicious, "
                          "reward retry (same screenshot)")
                    retry = self._scan_worker(img, report_empty=False,
                                              min_matches=3)
                    print(f"[smart] reward retry priced={retry} "
                          f"({'kept' if retry >= 3 else 'discarded, stash kept'})")
            else:
                priced = self._scan_worker(
                    img, report_empty=False,
                    ocr_matches=printed_matches)
                print(f"[smart] mode=reward priced={priced} "
                      f"stash_slots={len(stash_slots)}")
                if not priced and stash_fallback_plausible(
                        stash_slots, img.width, img.height, inventory):
                    print("[smart] reward pass empty, stash fallback")
                    _discard_pending()
                    self._stash_worker(img, stash_slots)
                elif not priced:
                    print("[smart] reward pass empty, no plausible "
                          "stash panel; not falling back")
                    _discard_pending()
                    self._scan_worker(img, report_empty=True)
                elif 1 <= priced <= 2 and len(stash_slots) >= 6:
                    print("[smart] reward pass sparse, stash retry "
                          "(same screenshot)")
                    retry = self._stash_worker(img, stash_slots,
                                               report_empty=False,
                                               min_matches=3)
                    print(f"[smart] stash retry priced={retry} "
                          f"({'kept' if retry >= 3 else 'discarded, reward kept'})")
            _flush_final()
            print(f"[timing] smart capture={_t_capture:.2f}s "
                  f"probe+printed={_t_probe:.2f}s "
                  f"worker={time.monotonic() - _t0 - _t_capture - _t_probe:.2f}s "
                  f"total={time.monotonic() - _t0:.2f}s mode={mode}")
        except Exception as e:  # noqa: BLE001 - panel must never hang
            self.show("Smart scan error",
                      f"Something went wrong: {e}\n"
                      "Try again; if it repeats, restart the overlay.",
                      auto_hide=True)
        finally:
            self._defer_scan_results = False
            self._pending_scan_results = []
            self._scanning = False
            self._stash_scanning = False

    def _left_panel_printed_matches(self, img, ninja):
        """Left-panel printed rows via both OCR crop variants,
        merged per-row (video82 probe: threshold 6 hits 0.24s)."""
        if (self._name_index is None
                or self._name_index[0] != ninja.fetched_at):
            self._name_index = (ninja.fetched_at,
                                build_name_index(ninja.categories))
        variant_lists = []
        _t0 = time.monotonic()
        def _variant(variant):
            lines = ocr_left_panel_retry_lines(img, variant=variant)
            return match_lines(lines, self._name_index[1])
        with ThreadPoolExecutor(max_workers=5) as pool:
            futs = {pool.submit(_variant, v): v
                    for v in ("threshold", "gray", "raw",
                              "text", "textthresh")}
            for fut, variant in futs.items():
                try:
                    variant_lists.append(fut.result())
                except Exception as e:  # noqa: BLE001
                    print(f"[ocr] left-panel retry ({variant}) "
                          f"failed: {e!r}")
        matches = consensus_printed_matches(variant_lists,
                                            img.width)
        matches = merge_ocr_matches(
            matches, ocr_missing_printed_rows(
                img, matches, self._name_index[1]))
        print(f"[ocr] left-panel consensus: "
              f"{len(matches)} printed hits in "
              f"{time.monotonic() - _t0:.2f}s")
        return matches

    def _scan_worker(self, img=None, report_empty=True,
                     min_matches=1, ocr_matches=None):
        """Reward/printed pass. Returns True if anything priced."""
        # Whole body guarded: any failure shows in the panel instead of
        # leaving it stuck on "Scanning…" (thread death = silent hang).
        _t_start = time.monotonic()
        _t = {}
        try:
            if img is None:
                try:
                    img = capture_screen()
                except ScanUnavailable as e:
                    self.show("Screen scan unavailable", str(e),
                              auto_hide=True)
                    return False
            _t["capture"] = time.monotonic() - _t_start
            self._progress("Screen scan", "Scanning… (fetching prices)")
            try:
                ninja = self.ninja.prices()
                _t["prices"] = time.monotonic() - _t_start - _t["capture"]
            except TradeUnavailable as e:
                self.show("Screen scan", f"poe.ninja unavailable: {e}", auto_hide=True)
                return False
            # Pass 1 (OCR printed names) and pass 2 (reward-grid icon
            # matching) run in parallel on the same screenshot. A
            # failure in either doesn't kill the other.
            self._progress("Screen scan", "Scanning…")
            ocr_state = {"matches": [], "error": None, "seconds": None}
            ocr_hits = threading.Event()
            def run_ocr():
                _ot0 = time.monotonic()
                if ocr_matches is not None:
                    ocr_state["matches"] = ocr_matches
                    if should_skip_reward_icon(ocr_matches, img.width):
                        ocr_hits.set()
                    # Probe variants can drop a row the full-screen
                    # pass reads (Greater/Lesser Jeweller's Orb,
                    # images 94050/07f12): merge full-screen OCR
                    # too instead of trusting the probe alone.
                    # Icon pass is skipped for printed panels, so
                    # this costs no extra wall time there.
                    try:
                        full = match_lines(
                            ocr_image_line_boxes(img),
                            self._name_index[1]
                            if self._name_index else
                            build_name_index(ninja.categories))
                        ocr_state["matches"] = \
                            consensus_printed_matches(
                                [ocr_state["matches"],
                                 left_panel_matches(full, img.width)],
                                img.width)
                    except Exception as e:  # noqa: BLE001
                        print(f"[ocr] full-screen merge failed: {e!r}")
                    ocr_state["seconds"] = time.monotonic() - _ot0
                    return
                try:
                    ocr_lines = ocr_image_line_boxes(img)
                    first_seconds = time.monotonic() - _ot0
                    if (self._name_index is None
                            or self._name_index[0] != ninja.fetched_at):
                        self._name_index = (
                            ninja.fetched_at,
                            build_name_index(ninja.categories))
                    ocr_state["matches"] = match_lines(
                        ocr_lines, self._name_index[1])
                    if should_skip_reward_icon(
                            ocr_state["matches"], img.width):
                        ocr_hits.set()
                    if should_ocr_retry(
                            len(ocr_state["matches"]), first_seconds,
                            printed_panel_detected(
                                ocr_state["matches"], img.width),
                            left_match=any(
                                m.get("rect")
                                and m["rect"][0] < img.width * 0.32
                                for m in ocr_state["matches"])):
                        # Full-screen OCR intermittently drops small
                        # printed rows (Runeshape Divine Orb, video
                        # ea91...; partial drops in many-row panels,
                        # video 4ca617...): one bounded retry on the
                        # upscaled/thresholded left-panel crop,
                        # merged per-row with the first pass so a
                        # row either pass read gets its pill.
                        _rt0 = time.monotonic()
                        # BOTH crop variants, merged per-row: the
                        # thresholded crop intermittently reads
                        # nothing on a static panel (video
                        # 81a4f854); the gray crop is an
                        # independent look. Either variant failing
                        # (timeout) must not lose the other.
                        def _rv(variant):
                            return match_lines(
                                ocr_left_panel_retry_lines(
                                    img, variant=variant),
                                self._name_index[1])
                        _variant_lists = [ocr_state["matches"]]
                        with ThreadPoolExecutor(max_workers=5) as _p:
                            _futs = {_p.submit(_rv, v): v for v in
                                     ("threshold", "gray", "raw",
                                      "text", "textthresh")}
                            for _fut, _variant in _futs.items():
                                try:
                                    _variant_lists.append(
                                        _fut.result())
                                except Exception as e:  # noqa: BLE001
                                    print(f"[ocr] left-panel retry "
                                          f"({_variant}) failed: {e!r}")
                        ocr_state["matches"] = \
                            consensus_printed_matches(
                                _variant_lists, img.width)
                        ocr_state["matches"] = merge_ocr_matches(
                            ocr_state["matches"],
                            ocr_missing_printed_rows(
                                img, ocr_state["matches"],
                                self._name_index[1]))
                        print(f"[ocr] left-panel consensus: "
                              f"{len(ocr_state['matches'])} printed "
                              f"hits in {time.monotonic() - _rt0:.2f}s")
                    ocr_state["seconds"] = time.monotonic() - _ot0
                    if should_skip_reward_icon(
                            ocr_state["matches"], img.width):
                        ocr_hits.set()
                except ScanUnavailable as e:
                    ocr_state["error"] = str(e)
                except Exception as e:  # noqa: BLE001 - icon pass lives
                    ocr_state["error"] = f"OCR failed: {e}"
                    print(f"[scan] OCR pass failed: {e!r}")
            ocr_thread = threading.Thread(target=run_ocr, daemon=True)
            ocr_thread.start()
            # Inventory beside reward window scans in parallel
            # with icon pass (was sequential after: +~1s Ritual).
            inv_state = {}
            def run_inventory():
                try:
                    if detect_inventory_slots(img):
                        _n, _m, _c, _mt = self._ensure_templates(
                            "Screen scan")
                        inv_state["inv"] = scan_inventory(
                            img, _n, _m, ninja.lookup, coarse=_c,
                            template_meta=_mt)
                except Exception as e:  # noqa: BLE001
                    print(f"[scan] inventory-in-reward failed: {e!r}")
            inv_thread = threading.Thread(target=run_inventory,
                                          daemon=True)
            inv_thread.start()
            # Printed-panel gate: give OCR a bounded head start so
            # >=3 printed rows skip reward icon geometry entirely
            # (video82 first geometry burned 2-3s, matched=1 false).
            ocr_thread.join(timeout=0.9)
            icon_result, icon_error = None, None
            if should_skip_reward_icon(ocr_state["matches"],
                                       img.width):
                print(f"[timing] reward icon pass skipped "
                      f"({len(ocr_state['matches'])} printed rows)")
            try:
                if should_skip_reward_icon(ocr_state["matches"],
                                           img.width):
                    raise _SkipIconPass
                names, matrix, coarse, metas = \
                    self._ensure_templates("Screen scan")
                icon_result = scan_reward_window(
                    img, names, matrix, ninja.lookup, coarse=coarse,
                    progress=lambda t: self._progress("Screen scan", t),
                    template_meta=metas, cancel_event=ocr_hits)
            except _SkipIconPass:
                icon_result, icon_error = None, None
            except (StashScanUnavailable, TradeUnavailable) as e:
                icon_error = str(e)
            except Exception as e:  # noqa: BLE001 - OCR results still show
                icon_error = f"icon matching failed: {e}"
                print(f"[scan] reward icon pass failed: {e!r}")
            _t["icon"] = time.monotonic() - _t_start
            # OCR join cap: see ocr_join_timeout — capped only when
            # the icon pass priced a real reward grid (>=3 matches);
            # sparse icon matches may be a printed panel + false
            # match, where OCR must land to place pills on rows.
            _join_t0 = time.monotonic()
            ocr_thread.join(timeout=ocr_join_timeout(
                len(icon_result.get("matches") or [])
                if icon_result else 0))
            _t["ocr_wait"] = time.monotonic() - _join_t0
            print(f"[timing] ctrl+f capture={_t.get('capture', 0):.2f}s "
                  f"prices={_t.get('prices', 0):.2f}s "
                  f"icon_done={_t['icon']:.2f}s "
                  f"ocr={ocr_state['seconds']} "
                  f"ocr_wait={_t['ocr_wait']:.2f}s "
                  f"total={time.monotonic() - _t_start:.2f}s "
                  f"ocr_alive={ocr_thread.is_alive()}")
            ocr_matches = ocr_state["matches"] if not ocr_thread.is_alive() else []
            ocr_error = ocr_state["error"]
            if icon_result and (should_skip_reward_icon(
                    ocr_matches, img.width) or not use_icon_result(
                    len(ocr_matches),
                    len(icon_result.get("matches") or []))):
                # Printed panel: discard icon pass entirely, even
                # >=3 matches — scenery can fake a grid and steal
                # the star from the printed best row (9d42).
                icon_result = None
            matches = merge_scan_matches(
                ocr_matches,
                icon_result["matches"] if icon_result else [])
            if len(matches) < min_matches:
                if not report_empty:
                    # Empty, or sparse smart-scan retry: don't draw,
                    # caller keeps the first pass's labels.
                    return len(matches)
                if not matches:
                    pass
                else:
                    return len(matches)  # smart-scan fallback will run
                if ocr_error and icon_error:
                    self.show("Screen scan unavailable",
                              f"{ocr_error}\n\n{icon_error}", auto_hide=True)
                    return False
                body = ("Nothing priced found on screen.\n\n"
                        "Ctrl+F auto-detects stash / reward / printed "
                        "windows. Gear rewards aren't icon-priced — "
                        "hover + Ctrl+E for those.")
                pill = [(img.width // 2, img.height - 40,
                         "Nothing priced found")]
                self._show_scan_results([], [], pill,
                                        "Screen scan", body)
                return False
            lines = []
            best = matches[0]
            if best["unit_value"] is not None and best["total"] > 0:
                lines.append(f"★ Best pick: {best['name']}"
                             + (f" x{best['count']}"
                                if best["count"] > 1 else "")
                             + f" — {format_price(best['total'], ninja.rates)}")
                lines.append("")
            for i, m in enumerate(matches[:25]):
                label = m["name"] + (f" x{m['count']}" if m["count"] > 1 else "")
                if i == 0 and best["total"] > 0:
                    label = "★ " + label
                price = (format_price(m["total"], ninja.rates)
                         if m["unit_value"] is not None
                         else "no poe.ninja price")
                lines.append(f"{label:<38} {price:>10}")
            if len(matches) > 25:
                lines.append(f"…and {len(matches) - 25} more")
            total = sum(m["total"] for m in matches)
            lines.append("")
            lines.append(f"Total on screen: {format_total_price(total, ninja.rates)}"
                         f"  •  {len(matches)} items")
            if icon_result and icon_result["unmatched_cells"]:
                lines.append(f"{icon_result['unmatched_cells']} reward "
                             "icons unrecognized (gear — Ctrl+E to price)")
            lines.append(f"League: {self.cfg['league']}  •  poe.ninja prices")
            # Price labels on the reward icons themselves — the core
            # deliverable: glance at the grid, grab the starred one.
            # Labels-only by default; full sorted panel only with
            # "show_scan_panel": true in config.json.
            specs, unrec, totals = [], [], []
            if self.cfg.get("stash_labels", True):
                # Icon labels AND printed-name pills together (icon
                # specs used to suppress OCR pills entirely — a false
                # icon match hid the Runeshape rows, 2026-12-20).
                icon_slots = icon_result["slots"] if icon_result else []
                specs = label_specs(
                    ctrlf_label_slots(matches, icon_slots, img.width, img.height),
                    ninja.rates, highlight_best=True)
                if icon_result:
                    unrec = (icon_result["unrecognized_rects"]
                             if self.cfg.get("stash_labels_unrecognized")
                             else [])
                print(f"[labels] {len(specs)} ctrl+f label specs "
                      f"for {len(matches)} priced matches: "
                      + ", ".join(m["name"] for m in matches))
                # Inventory open beside a reward window (Ritual
                # Favours): price it too + total pill, star stays
                # on the reward best pick (Pierre 2026-12-21:
                # inventory total missing in reward mode).
                try:
                    inv_thread.join(timeout=10)
                    inv = inv_state.get("inv")
                    if True:
                        if inv and inv.get("slots"):
                            specs = specs + label_specs(
                                inv["slots"], ninja.rates)
                            totals = totals + total_pill_specs(
                                [("Inventory", inv, (0.82, 0.86),
                                  "gold")], img.size, ninja.rates)
                except Exception as e:  # noqa: BLE001
                    print(f"[scan] inventory-in-reward failed: {e!r}")
            if not specs and not self.cfg.get("show_scan_panel", False):
                # OCR-only hit without positions, or labels off:
                # one best-pick pill so the scan still answers.
                text = f"★ {best['name']}"
                if best["count"] > 1:
                    text += f" x{best['count']}"
                if best["unit_value"] is not None and best["total"] > 0:
                    text += f" — {format_price(best['total'], ninja.rates)}"
                totals = [(img.width // 2, img.height - 40, text)]
            self._show_scan_results(specs, unrec, totals,
                                    "Screen scan", "\n".join(lines))
            return len(matches)
        except Exception as e:  # noqa: BLE001 - panel must never hang
            self.show("Screen scan error",
                      f"Something went wrong: {e}\n"
                      "Try again; if it repeats, restart the overlay.",
                      auto_hide=True)
            return False

    # ---------------------------------------------------------- stash pass
    def _stash_worker(self, img=None, stash_slots=None,
                      report_empty=True, inventory_only=False,
                      min_matches=1):
        """Stash+inventory pass. Returns True if anything priced.

        inventory_only: Ctrl+F with only the inventory open — skip
        the stash icon pass and Unique-tab OCR entirely, price just
        the inventory grid (fast path, no reward geometries)."""
        # Whole body guarded: any failure shows in the panel instead of
        # leaving it stuck on "Scanning stash icons…" forever.
        try:
            if img is None:
                try:
                    img = capture_screen()
                except ScanUnavailable as e:
                    self.show("Stash scan unavailable", str(e),
                              auto_hide=True)
                    return False
            # Debug screenshot for calibration help: cropped JPEG in a
            # background thread. (Full-res PNG save took ~1.8s and ran
            # before the panel even updated.)
            def _save_debug():
                try:
                    img.crop((0, 0, int(img.width * 0.30), img.height)) \
                        .save(DEBUG_PATH, quality=80)
                except OSError:
                    pass
            threading.Thread(target=_save_debug, daemon=True).start()
            self._progress("Stash scan", "Scanning stash… (fetching prices)")
            try:
                ninja = self.ninja.prices()
                self._ensure_templates("Stash scan")
            except (TradeUnavailable, StashScanUnavailable) as e:
                self.show("Stash scan unavailable", str(e), auto_hide=True)
                return False
            names, matrix, coarse, metas = self._templates
            grid = grid_from_config(self.cfg)
            # Unique Collection cards print owned names in header
            # bands ("COAT OF RED", unowned "???") that icon
            # matching cannot see (image-30eddcfb). OCR the stash
            # panel crop in parallel with the icon passes on the
            # SAME screenshot; best-effort, join-capped so a slow
            # OCR never delays stash labels.
            printed_state = {"matches": []}
            def run_printed():
                try:
                    printed_state["matches"] = \
                        unique_collection_matches(img, ninja.categories)
                    if printed_state["matches"]:
                        print("[unique-tab] printed: " + ", ".join(
                            m["name"]
                            for m in printed_state["matches"]))
                except Exception as e:  # noqa: BLE001 - icon pass lives
                    print(f"[unique-tab] printed-name OCR failed: {e!r}")
            printed_thread = threading.Thread(target=run_printed,
                                              daemon=True)
            if not inventory_only:
                printed_thread.start()

            def stage(text):
                self._progress("Stash scan", text)

            def scan_stash_part():
                if inventory_only:
                    return None, "inventory only"
                if grid is not None:
                    return (scan_stash(img, grid, names, matrix,
                                       ninja.lookup, coarse=coarse,
                                       progress=stage,
                                       template_meta=metas),
                            "manual grid")
                slots = stash_slots if stash_slots is not None \
                    else detect_slots(img)
                result = scan_slots(img, slots, names, matrix,
                                    ninja.lookup, coarse=coarse,
                                    progress=stage,
                                    template_meta=metas) if slots else None
                return result, f"{len(slots)} slots detected"

            def scan_inventory_part():
                # Same screenshot: inventory grid (right panel, fixed
                # 12x5 cells). Stackables, gems, tablets and uniques
                # (multi-cell footprint match) price here; rare gear
                # won't.
                return scan_inventory(
                    img, names, matrix, ninja.lookup,
                    coarse=coarse, progress=stage, template_meta=metas)

            try:
                stage("Scanning stash + inventory…")
                # Stash and inventory are independent regions of the
                # same screenshot; unique/gem matrices are prewarmed
                # before this point, so the two passes can overlap.
                with ThreadPoolExecutor(max_workers=2) as pool:
                    stash_future = pool.submit(scan_stash_part)
                    inv_future = pool.submit(scan_inventory_part)
                    result, mode = stash_future.result()
                    inv_result = inv_future.result()
                # Wait for printed-name OCR only when the icon
                # result is sparse/tiny (Unique Collection tab:
                # card art matches ~nothing, total <0.01 ex). A
                # rich normal tab must not pay OCR latency.
                # Unique-tab signature (Beira image-61e17a9c): few
                # stash slots and/or a unique-flagged slot — the
                # printed anchor must land, so wait for OCR even
                # if the icon result looks "rich" by total.
                _slots = result.get("slots", []) if result else []
                rich = bool(result
                            and len(result.get("matches", [])) >= 3
                            and result.get("total_value", 0) > 0.05
                            and len(_slots) > 12
                            and not any(s.get("unique")
                                        for s in _slots))
                if not inventory_only:
                    printed_thread.join(timeout=0 if rich else 2.5)
                if not inventory_only and printed_thread.is_alive():
                    print("[unique-tab] printed-name OCR slow, "
                          "skipping this scan")
                elif not inventory_only:
                    result = merge_printed_unique_matches(
                        result, printed_state["matches"])
                if result is None and inv_result is None:
                    if not report_empty:
                        return False  # smart-scan fallback will run
                    self.show("Stash scan",
                              "No occupied stash slots detected.\n\n"
                              "Open your stash (any tab) and press "
                              "Ctrl+F again. If it still finds nothing, "
                              "send stash_debug.jpg (saved next to the "
                              "app) for calibration.", auto_hide=True)
                    return False
            except StashScanUnavailable as e:
                self.show("Stash scan unavailable", str(e), auto_hide=True)
                return False

            def section(title, res, top_n):
                out = [f"— {title} —"]
                if res is None:
                    out.append("No occupied slots detected.")
                    return out
                for m in res["matches"][:top_n]:
                    label = m["name"] + (f" x{m['count']}"
                                         if m["count"] > 1 else "")
                    if m["unit_value"] is None:
                        out.append(f"{label:<38} "
                                   f"{'no poe.ninja price':>10}")
                    else:
                        out.append(f"{label:<38} "
                                   f"{format_price(m['total'], ninja.rates):>10}")
                if len(res["matches"]) > top_n:
                    out.append(f"…and {len(res['matches']) - top_n} more")
                if not res["matches"]:
                    out.append("Slots found but no icons recognized.")
                out.append(f"{title} total: "
                           f"{format_total_price(res['total_value'], ninja.rates)}")
                out.append(f"{res['occupied_cells']} occupied slots, "
                           f"{res['unmatched_cells']} unrecognized "
                           f"(gear/rare icons aren't priced)")
                return out

            if inventory_only:
                lines = section("Inventory", inv_result, 20)
            else:
                lines = section("Stash tab", result, 20)
                lines.append("")
                lines += section("Inventory", inv_result, 12)
            combined = ((result["total_value"] if result else 0)
                        + (inv_result["total_value"] if inv_result else 0))
            lines.append("")
            lines.append(f"Combined total: "
                         f"{format_total_price(combined, ninja.rates)} • {mode}")
            lines.append("Estimate only — Ctrl+E anything valuable to confirm.")
            priced = (len(result["matches"]) if result else 0) \
                + (len(inv_result["matches"]) if inv_result else 0)
            self._last_stash_suspicious = stash_result_suspicious(
                result.get("slots", []) if result else [], img.width)
            if priced < min_matches and not report_empty \
                    and not inventory_only:
                # Sparse smart-scan retry: don't draw over the
                # first pass unless clearly better (>= min_matches).
                return priced
            # Labels + total-worth pills (stash bottom, inventory
            # bottom) by default; full panel only with
            # "show_scan_panel": true in config.json.
            specs, unrec = [], []
            if self.cfg.get("stash_labels", True):
                all_slots = ((result.get("slots", []) if result else [])
                             + (inv_result.get("slots", [])
                                if inv_result else []))
                specs = label_specs(all_slots, ninja.rates)
                if self.cfg.get("stash_labels_unrecognized"):
                    unrec = ((result.get("unrecognized_rects", [])
                              if result else [])
                             + (inv_result.get("unrecognized_rects", [])
                                if inv_result else []))
                print(f"[labels] {len(specs)} label specs from "
                      f"{len(all_slots)} slots (stash + inventory)")
            else:
                print("[labels] stash_labels disabled in config")
            totals = total_pill_specs(
                ([("Inventory", inv_result, (0.82, 0.86), "gold")]
                 if inventory_only else
                 [("Stash", result, (0.13, 0.78), "stash"),
                  ("Inventory", inv_result, (0.82, 0.86), "gold")]),
                img.size, ninja.rates)
            self._show_scan_results(
                specs, unrec, totals,
                "Inventory scan" if inventory_only else "Stash scan",
                "\n".join(lines))
            if inventory_only:
                # Occupied-but-unpriced (rare gear) still counts as
                # handled: no slow reward fallback for it. Report
                # >=1 so smart scan doesn't fall back; priced count
                # itself is in the log line above via matches.
                if inv_result and inv_result["matches"]:
                    return len(inv_result["matches"])
                return 1 if inv_result and \
                    inv_result["occupied_cells"] else 0
            return priced
        except Exception as e:  # noqa: BLE001 - panel must never hang
            self.show("Stash scan error",
                      f"Something went wrong: {e}\n"
                      "Try again; if it repeats, restart the overlay.",
                      auto_hide=True)
            return False

    # --------------------------------------------------------------- panels
    def _category_panel(self, title: str, categories: list[str], top_n: int = 18):
        self.show(title, "Loading prices…", near_mouse=False)
        def worker():
            try:
                ninja = self.ninja.prices()
            except TradeUnavailable as e:
                self.show(title, f"poe.ninja unavailable: {e}", near_mouse=False)
                return
            lines = []
            for cat in categories:
                rows = ninja.categories.get(cat, [])[:top_n]
                if not rows:
                    continue
                lines.append(f"— {cat} —")
                for name, value in rows:
                    lines.append(f"{name:<38} {format_price(value, ninja.rates):>10}")
                lines.append("")
            lines.append(f"League: {self.cfg['league']}  •  1 div = "
                         f"{ninja.rates.get('chaos', 0):.1f} chaos = "
                         f"{ninja.rates.get('exalted', 0):.0f} ex")
            lines.append(f"Prices {price_age_text(ninja.fetched_at)} "
                         f"({display_hotkey(self.hotkeys['hotkey_refresh_prices'])} to refresh)")
            self.show(title, "\n".join(lines) or "No data.", near_mouse=False)
        threading.Thread(target=worker, daemon=True).start()

    def currency_panel(self):
        self._category_panel("Currency prices", ["Currency", "Fragments"])

    def expedition_panel(self):
        # NOTE: poe.ninja has no Runeshape-combination endpoint; this shows
        # the Expedition flux/logbook + rune prices that feed combinations,
        # most valuable first. See README limitation note.
        self._category_panel("Expedition prices (verisium, alloys, flux, logbooks)",
                             ["Verisium", "Expedition", "Runes"], top_n=15)

    def ritual_panel(self):
        # Ritual tribute rewards are mostly Omens; poe.ninja Ritual category
        # prices them directly, most valuable first = best tribute picks.
        self._category_panel("Ritual rewards (omens by value)", ["Ritual"],
                             top_n=20)

    def abyss_panel(self):
        # poe.ninja Abyss category: desecration bones (Gnawed/Preserved/
        # Ancient/Altered), the Gaze jewels, etc., most valuable first.
        self._category_panel("Abyss prices (bones, gazes by value)",
                             ["Abyss"], top_n=20)

    def breach_panel(self):
        # poe.ninja Breach category: catalysts (plain + Refined),
        # Breachstone, Breach Splinter, most valuable first.
        self._category_panel("Breach prices (catalysts by value)",
                             ["Breach"], top_n=30)

    def exchange_panel(self):
        self.show("Currency exchange", "Loading prices…",
                  near_mouse=False)
        def worker():
            try:
                ninja = self.ninja.prices()
            except TradeUnavailable as e:
                self.show("Currency exchange",
                          f"poe.ninja unavailable: {e}", near_mouse=False)
                return
            self.show("Currency exchange helper",
                      "\n".join(exchange_lines(ninja, self.hotkeys)),
                      near_mouse=False,
                      actions=[("Refresh prices", self.refresh_prices)])
        threading.Thread(target=worker, daemon=True).start()

    def refresh_prices(self):
        """Ctrl+Shift+R: force poe.ninja revalidation (ETag; max
        once/30s). Shows a small confirmation panel."""
        def worker():
            try:
                ninja, did = self.ninja.refresh()
            except TradeUnavailable as e:
                self.show("Prices", f"Refresh failed: {e}",
                          near_mouse=False)
                return
            self.trade.rates = ninja.rates
            self._name_index = (ninja.fetched_at,
                                build_name_index(ninja.categories))
            note = ("Revalidated with poe.ninja." if did else
                    "Already revalidated <30s ago — background "
                    "checks run every 2 min; poe.ninja data only "
                    "changes ~hourly upstream.")
            self.show("Prices refreshed",
                      f"{note}\nPrices {price_age_text(ninja.fetched_at)}"
                      f"  •  1 div = {ninja.rates.get('chaos', 0):.1f} "
                      f"chaos = {ninja.rates.get('exalted', 0):.0f} ex",
                      near_mouse=False)
            print(f"[prices] manual refresh did_fetch={did} "
                  f"age={price_age_text(ninja.fetched_at)}")
        threading.Thread(target=worker, daemon=True).start()

    def loot_new_map(self):
        closed = self.loot.new_map()
        rates = self.trade.rates or {}
        print(f"[loot] map #{closed['map']} closed: "
              f"{closed['items']} items, "
              f"{format_price(closed['divine'], rates)} in "
              f"{_fmt_duration(closed['seconds'])}; "
              f"now on map #{self.loot.current_map}")
        self.loot_panel()

    def loot_reset(self):
        self.loot.reset()
        self.loot_panel()

    def loot_panel(self):
        rates = self.trade.rates
        if not rates:
            try:
                rates = self.ninja.prices().rates
            except TradeUnavailable:
                rates = {}
        lines = loot_lines(self.loot, rates, hotkeys=self.hotkeys)
        lines.append(f"Prices {self.ninja.age_text()} "
                     f"({display_hotkey(self.hotkeys['hotkey_refresh_prices'])} to refresh)")
        self.show("Loot session (per map)", "\n".join(lines),
                  near_mouse=False,
                  actions=[(f"New map ({display_hotkey(self.hotkeys['hotkey_loot_new_map'])})", self.loot_new_map),
                           ("Reset session", self.loot_reset)])

    # ---------------------------------------------------------- keybinds
    def _close_btn_text(self):
        combo = self.hotkeys.get("hotkey_hide", "esc")
        return f"Close ({display_hotkey(combo)})" if combo else "Close"

    def _action_handlers(self):
        return {
            "hotkey_price_check": self.price_check,
            "hotkey_scan": self.smart_scan,
            "hotkey_exchange": self.exchange_panel,
            "hotkey_currency": self.currency_panel,
            "hotkey_expedition": self.expedition_panel,
            "hotkey_ritual": self.ritual_panel,
            "hotkey_abyss": self.abyss_panel,
            "hotkey_breach": self.breach_panel,
            "hotkey_loot": self.loot_panel,
            "hotkey_loot_new_map": self.loot_new_map,
            "hotkey_refresh_prices": self.refresh_prices,
            "hotkey_hide": self.hide,
            "hotkey_settings": self.settings_panel,
        }

    def _register_hotkeys(self):
        """(Re)register all global hotkeys from self.hotkeys.

        A combo the keyboard library rejects is reported and
        skipped — one bad bind never stops the rest."""
        for handle in self._hotkey_handles.values():
            try:
                keyboard.remove_hotkey(handle)
            except Exception:  # noqa: BLE001 - already gone
                pass
        self._hotkey_handles = {}
        handlers = self._action_handlers()
        for config_key, label in HOTKEY_ACTIONS:
            combo = self.hotkeys.get(config_key, "")
            if not combo:
                continue
            fn = handlers[config_key]
            try:
                # Guard: while the editor captures a combo, global
                # hotkeys must not fire the old actions.
                self._hotkey_handles[config_key] = keyboard.add_hotkey(
                    combo, lambda fn=fn: self._capture_key is None
                    and self.root.after(0, fn))
            except Exception as e:  # noqa: BLE001 - report, keep going
                print(f"[keybinds] {label}: could not register "
                      f"{display_hotkey(combo)} ({e!r})")

    def apply_hotkeys(self, new_hotkeys: dict, save: bool = True):
        """Apply binds live + persist to config.json."""
        self.hotkeys = dict(new_hotkeys)
        self.cfg.update(self.hotkeys)
        self._register_hotkeys()
        try:
            self.close_btn.config(text=self._close_btn_text())
        except Exception:  # noqa: BLE001 - window not built yet
            pass
        if save:
            try:
                save_hotkeys(self.hotkeys)
            except OSError as e:
                print(f"[keybinds] could not save config.json: {e!r}")
        self._refresh_settings_buttons()

    def settings_panel(self):
        """Keybind editor: click an action, press the new combo.

        Applies live and saves to config.json. Delete/Backspace
        while capturing unbinds; Esc cancels (except when rebinding
        Hide itself, where Esc assigns Esc). Duplicates are
        rejected; known EE2/Windows clashes warn but still bind."""
        self._disarm_auto_hide()
        self.labels.hide()
        if self._settings_win is not None:
            try:
                self._settings_win.deiconify()
                self._settings_win.lift()
                self._settings_win.focus_force()
                self._refresh_settings_buttons()
                return
            except Exception:  # noqa: BLE001 - window was destroyed
                self._settings_win = None
        win = tk.Toplevel(self.root)
        self._settings_win = win
        win.title("Exalt Eye — Keybind settings")
        win.attributes("-topmost", True)
        win.configure(bg=self.BG)
        win.resizable(False, False)
        tk.Label(win, text="Exalt Eye — Keybind settings", bg=self.BG,
                 fg=self.ACCENT, font=("Segoe UI", 13, "bold"),
                 anchor="w").pack(fill="x", padx=12, pady=(10, 2))
        tk.Label(win, text="Click an action, then press the new key "
                           "combination. Applies immediately and "
                           "saves to config.json.\nDelete unbinds, "
                           "Esc cancels capture.",
                 bg=self.BG, fg=self.MUTED, justify="left",
                 anchor="w").pack(fill="x", padx=12, pady=(0, 8))
        self._settings_buttons = {}
        for config_key, label in HOTKEY_ACTIONS:
            row = tk.Frame(win, bg=self.BG)
            row.pack(fill="x", padx=12, pady=1)
            tk.Label(row, text=label, bg=self.BG, fg=self.FG,
                     width=34, anchor="w").pack(side="left")
            btn = tk.Button(
                row, width=18, bg="#2a2118", fg=self.ACCENT,
                relief="flat",
                command=lambda k=config_key: self._start_capture(k))
            btn.pack(side="right")
            self._settings_buttons[config_key] = btn
        self._settings_status = tk.Label(
            win, text="", bg=self.BG, fg=self.MUTED, justify="left",
            anchor="w", wraplength=460)
        self._settings_status.pack(fill="x", padx=12, pady=(8, 4))
        btn_row = tk.Frame(win, bg=self.BG)
        btn_row.pack(fill="x", padx=12, pady=(2, 10))
        tk.Button(btn_row, text="Reset defaults",
                  command=self._reset_hotkeys, bg="#2a2118",
                  fg=self.FG, relief="flat", padx=8).pack(side="left")
        tk.Button(btn_row, text="Close", command=self._close_settings,
                  bg="#2a2118", fg=self.FG, relief="flat",
                  padx=8).pack(side="right")
        tk.Label(win, text="Alpha — bug reports & ideas: "
                           "exalteye@muse.ai\n(include a screenshot, "
                           "your resolution, and what happened)",
                 bg=self.BG, fg=self.MUTED, justify="left",
                 anchor="w").pack(fill="x", padx=12, pady=(0, 10))
        win.bind("<KeyPress>", self._capture_keypress)
        win.protocol("WM_DELETE_WINDOW", self._close_settings)
        self._refresh_settings_buttons()
        win.update_idletasks()
        x = max((win.winfo_screenwidth() - win.winfo_width()) // 2, 0)
        y = max((win.winfo_screenheight() - win.winfo_height()) // 3, 0)
        win.geometry(f"+{x}+{y}")
        win.focus_force()

    def _close_settings(self):
        self._capture_key = None
        if self._settings_win is not None:
            try:
                self._settings_win.destroy()
            except Exception:  # noqa: BLE001 - already gone
                pass
            self._settings_win = None

    def _refresh_settings_buttons(self):
        for config_key, btn in self._settings_buttons.items():
            try:
                if config_key == self._capture_key:
                    btn.config(text="Press keys…", fg=self.GOOD)
                else:
                    btn.config(
                        text=display_hotkey(
                            self.hotkeys.get(config_key, "")),
                        fg=self.ACCENT)
            except Exception:  # noqa: BLE001 - window closing
                pass

    def _settings_note(self, text):
        if self._settings_status is not None:
            try:
                self._settings_status.config(text=text)
            except Exception:  # noqa: BLE001 - window closing
                pass

    def _start_capture(self, config_key):
        self._capture_key = config_key
        label = dict(HOTKEY_ACTIONS)[config_key]
        self._settings_note(f"Press the new combination for "
                            f"“{label}” (Delete unbinds, Esc cancels).")
        self._refresh_settings_buttons()
        if self._settings_win is not None:
            self._settings_win.focus_force()

    def _capture_keypress(self, event):
        if self._capture_key is None:
            return
        config_key = self._capture_key
        sym = (event.keysym or "").lower()
        if sym == "escape" and config_key != "hotkey_hide":
            self._capture_key = None
            self._settings_note("Capture cancelled.")
            self._refresh_settings_buttons()
            return "break"
        if sym in ("delete", "backspace"):
            combo = ""
        else:
            combo = combo_from_tk_event(event.keysym, event.state)
            if combo is None:
                return "break"  # bare modifier — keep waiting
        label = dict(HOTKEY_ACTIONS)[config_key]
        dup = find_duplicate(self.hotkeys, config_key, combo)
        if dup:
            self._settings_note(
                f"{display_hotkey(combo)} is already bound to "
                f"“{dup}” — pick another combination.")
            return "break"  # stay in capture mode
        self._capture_key = None
        new = dict(self.hotkeys)
        new[config_key] = combo
        self.apply_hotkeys(new)
        warns = hotkey_warnings(combo, config_key)
        note = f"{label}: {display_hotkey(combo)} (saved)."
        if warns:
            note += "\n⚠ " + "\n⚠ ".join(warns)
        self._settings_note(note)
        print(f"[keybinds] {label} -> {display_hotkey(combo)}")
        return "break"

    def _reset_hotkeys(self):
        self._capture_key = None
        self.apply_hotkeys(dict(HOTKEY_DEFAULTS))
        self._settings_note("Keybinds reset to defaults (saved).")
        print("[keybinds] reset to defaults")

    # ----------------------------------------------------------------- run
    def run(self):
        for problem in self._hotkey_problems:
            print(f"[keybinds] {problem}")
        self._register_hotkeys()
        print(f"Exalt Eye running — league: {self.cfg['league']}")
        for config_key, label in HOTKEY_ACTIONS:
            print(f"  {display_hotkey(self.hotkeys.get(config_key, '')):<16} {label}")
            for warn in hotkey_warnings(
                    self.hotkeys.get(config_key, ""), config_key):
                print(f"      ⚠ {warn}")
        timeout, hide_on_click = auto_hide_settings(self.cfg)
        bits = []
        if hide_on_click:
            bits.append("click")
        if timeout > 0:
            bits.append(f"{timeout:g}s timeout")
        print("  Scan results also hide on "
              + (" + ".join(bits) if bits else "the Hide keybind")
              + ". Ctrl+C in this console quits.")
        self.root.mainloop()


if __name__ == "__main__":
    Overlay(load_config()).run()
