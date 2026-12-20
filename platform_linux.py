"""Linux platform layer for Exalt Eye (alpha).

Everything Windows-specific from the original build lives behind this
module's Linux equivalents:

* screenshot: mss (X11) -> Pillow ImageGrab (X11) -> grim /
  gnome-screenshot / spectacle one-shot tools when installed
  (Wayland compositors block silent capture; those tools use the
  compositor's own screenshot path and may prompt).
* OCR: Tesseract via pytesseract (the `tesseract` binary must be
  installed from the distro; pytesseract is only a wrapper).
* global hotkeys + sending Ctrl+C + click-to-hide: pynput
  (X11 / XWayland only — native Wayland deliberately gives apps no
  global key/mouse snooping, so hotkeys will not fire while a native
  Wayland window has focus; an X11 session is the supported setup).
* click-through label pills: X11 shape extension (python-xlib),
  best effort.

All third-party imports are lazy so importing this module (and the
pure matching logic) works headless with nothing installed.
One action per manual keypress only — no polling, no recording.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import threading
import time

OCR_TIMEOUT_SECONDS = 15
_pytesseract_missing = False
_ocr_logged = False


class ScanUnavailable(Exception):
    """Screenshot/OCR couldn't run; message is shown to the user as-is."""


def session_type() -> str:
    """'wayland', 'x11', or '' — for diagnostics and error messages."""
    kind = (os.environ.get("XDG_SESSION_TYPE") or "").lower()
    if kind in ("wayland", "x11"):
        return kind
    if os.environ.get("WAYLAND_DISPLAY"):
        return "wayland"
    if os.environ.get("DISPLAY"):
        return "x11"
    return ""


# --------------------------------------------------------------------------
# Screenshot (one shot per manual hotkey press)
# --------------------------------------------------------------------------

def _looks_blank(img) -> bool:
    """True for an all-black frame (Wayland capture silently failing
    through XWayland returns black instead of raising)."""
    try:
        extrema = img.convert("L").getextrema()
        return extrema[1] < 5
    except Exception:  # noqa: BLE001 - never block a real screenshot
        return False


def _capture_mss():
    import mss  # raises ImportError if absent
    from PIL import Image
    with mss.mss() as sct:
        # monitors[0] is the combined virtual screen; [1] is primary.
        monitor = sct.monitors[1] if len(sct.monitors) > 1 \
            else sct.monitors[0]
        shot = sct.grab(monitor)
    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def _capture_imagegrab():
    from PIL import ImageGrab
    img = ImageGrab.grab()  # X11 only in Pillow
    if img is None:
        raise RuntimeError("ImageGrab returned nothing")
    return img.convert("RGB")


def _capture_tool():
    """One-shot screenshot via a compositor tool, if installed.

    grim (wlroots/Sway/Hyprland), gnome-screenshot (GNOME),
    spectacle (KDE). These go through the compositor, so they are
    the only route that can work on native Wayland; some desktops
    flash or prompt. Still exactly one frame per hotkey press."""
    from PIL import Image
    candidates = (
        ("grim", ["grim", "{path}"]),
        ("gnome-screenshot", ["gnome-screenshot", "-f", "{path}"]),
        ("spectacle", ["spectacle", "-b", "-n", "-o", "{path}"]),
    )
    for name, argv in candidates:
        exe = shutil.which(name)
        if not exe:
            continue
        with tempfile.NamedTemporaryFile(
                suffix=".png", delete=False) as tmp:
            path = tmp.name
        try:
            cmd = [exe if a == name else a.format(path=path)
                   for a in argv]
            subprocess.run(cmd, check=True, timeout=10,
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            with Image.open(path) as img:
                return img.convert("RGB")
        except Exception:  # noqa: BLE001 - try the next tool
            continue
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
    raise RuntimeError("no screenshot tool (grim/gnome-screenshot/"
                       "spectacle) available")


def capture_screen():
    """One screenshot of the primary monitor (PIL Image, RGB).

    Tries mss, then Pillow ImageGrab, then compositor tools.
    Raises ScanUnavailable with Linux-specific guidance."""
    errors = []
    for label, fn in (("mss", _capture_mss),
                      ("ImageGrab", _capture_imagegrab),
                      ("screenshot tool", _capture_tool)):
        try:
            img = fn()
        except ImportError:
            errors.append(f"{label} not installed")
            continue
        except Exception as e:  # noqa: BLE001 - try next backend
            errors.append(f"{label}: {e}")
            continue
        if img is None or _looks_blank(img):
            errors.append(f"{label}: blank frame")
            continue
        return img.convert("RGB")
    hint = ("On Wayland, silent capture is blocked by design: use an "
            "X11 session for the supported setup, or install grim "
            "(Sway/Hyprland) / gnome-screenshot (GNOME) / spectacle "
            "(KDE) and retry — your desktop may ask permission."
            if session_type() == "wayland" else
            "Check the game is Borderless/Windowed Fullscreen (not "
            "exclusive fullscreen) on the primary monitor.")
    raise ScanUnavailable(
        "Screenshot failed (" + "; ".join(errors) + ").\n" + hint)


# --------------------------------------------------------------------------
# OCR (Tesseract)
# --------------------------------------------------------------------------

def tesseract_boxes_from_data(data: dict) -> list[tuple]:
    """pytesseract image_to_data dict -> [(text,x,y,w,h)] word boxes.

    Drops empty words and negative-confidence rows. Pure."""
    boxes = []
    for i, text in enumerate(data.get("text", [])):
        if not text or not text.strip():
            continue
        try:
            conf = float(data.get("conf", [0] * (i + 1))[i])
        except (TypeError, ValueError, IndexError):
            conf = 0.0
        if conf < 0:
            continue
        boxes.append((text.strip(), float(data["left"][i]),
                      float(data["top"][i]), float(data["width"][i]),
                      float(data["height"][i])))
    return boxes


def _ocr_tesseract_boxes(img, lossless: bool = False,
                         timeout: float = OCR_TIMEOUT_SECONDS):
    import pytesseract  # raises ImportError if absent
    # Sparse-text mode finds printed names anywhere on a full frame;
    # block mode suits the binarized stack-count sheet / retry crop.
    psm = 6 if lossless or max(img.size) < 1600 else 11
    data = pytesseract.image_to_data(
        img, lang="eng", config=f"--psm {psm}",
        output_type=pytesseract.Output.DICT, timeout=timeout)
    return tesseract_boxes_from_data(data)


def ocr_image_boxes(img, timeout: float = OCR_TIMEOUT_SECONDS + 10,
                    lossless: bool = False) -> list[tuple]:
    """OCR an image -> [(text,x,y,w,h)] word boxes via Tesseract.

    Hard time-boxed in a daemon thread so a hung Tesseract can never
    stick the panel. Raises ScanUnavailable with distro install
    instructions when pytesseract or the tesseract binary is missing.
    A 0-word result is returned as [] (nothing readable), not an
    error — the caller logs its own per-pass summary."""
    global _pytesseract_missing, _ocr_logged
    if _pytesseract_missing:
        raise ScanUnavailable(_tesseract_install_hint())
    result: dict = {}

    def _work():
        global _pytesseract_missing, _ocr_logged
        try:
            boxes = _ocr_tesseract_boxes(
                img, lossless=lossless,
                timeout=max(1.0, timeout - 2))
            if boxes and not _ocr_logged:
                _ocr_logged = True
                print(f"[ocr] Tesseract works: {len(boxes)} words "
                      f"on {img.size[0]}x{img.size[1]}")
            result["boxes"] = boxes
        except ImportError:
            _pytesseract_missing = True
            result["error"] = ScanUnavailable(_tesseract_install_hint())
        except Exception as e:  # noqa: BLE001 - binary missing etc.
            # pytesseract raises TesseractNotFoundError when the
            # binary is absent; anything else is reported as-is.
            if "tesseract" in type(e).__name__.lower() or \
                    "not found" in str(e).lower() or \
                    "not installed" in str(e).lower():
                _pytesseract_missing = True
                result["error"] = ScanUnavailable(
                    _tesseract_install_hint())
            else:
                print(f"[ocr] Tesseract failed: {e!r}")
                result["error"] = ScanUnavailable(
                    f"Tesseract OCR failed: {e}")

    worker = threading.Thread(target=_work, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise ScanUnavailable(
            f"OCR timed out after {timeout:.0f}s — Tesseract may be "
            "stuck. Try again; if it persists, restart the overlay.")
    if "error" in result:
        raise result["error"]
    return result.get("boxes", [])


def _tesseract_install_hint() -> str:
    return ("No OCR engine: Tesseract is not installed.\n"
            "Install the binary from your distro, then restart:\n"
            "  Debian/Ubuntu:  sudo apt install tesseract-ocr\n"
            "  Fedora:         sudo dnf install tesseract\n"
            "  Arch:           sudo pacman -S tesseract\n"
            "and the Python wrapper:  pip install -r requirements.txt")


# --------------------------------------------------------------------------
# Global hotkeys + Ctrl+C + click watcher (pynput, X11/XWayland)
# --------------------------------------------------------------------------

_MODIFIER_NAMES = {
    "ctrl_l": "ctrl", "ctrl_r": "ctrl", "ctrl": "ctrl",
    "alt_l": "alt", "alt_r": "alt", "alt": "alt", "alt_gr": "alt",
    "shift_l": "shift", "shift_r": "shift", "shift": "shift",
    "cmd_l": "win", "cmd_r": "win", "cmd": "win",
}
_NAMED_KEY_NAMES = {
    "esc": "esc", "space": "space", "tab": "tab", "enter": "enter",
    "backspace": "backspace", "delete": "delete", "insert": "insert",
    "home": "home", "end": "end", "page_up": "page up",
    "page_down": "page down", "up": "up", "down": "down",
    "left": "left", "right": "right", "caps_lock": "caps lock",
    "num_lock": "num lock", "scroll_lock": "scroll lock",
    "print_screen": "print screen", "pause": "pause", "menu": "menu",
}


def normalize_key_name(name: str | None, char: str | None = None):
    """pynput key (name/char) -> canonical combo part or None. Pure.

    'ctrl_l'->'ctrl', 'f3'->'f3', 'page_up'->'page up', char 'E'->'e'.
    Shifted punctuation is left as-is here; combo matching also
    tries the unshifted base key (see matching_combo)."""
    if name:
        key = name.lower()
        if key in _MODIFIER_NAMES:
            return _MODIFIER_NAMES[key]
        if key in _NAMED_KEY_NAMES:
            return _NAMED_KEY_NAMES[key]
        if len(key) > 1 and key[0] == "f" and key[1:].isdigit():
            return key
        if len(key) == 1:
            return key
    if char:
        return char.lower()
    return None


_SHIFTED_BASE = {"!": "1", "@": "2", "#": "3", "$": "4", "%": "5",
                 "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
                 "_": "-", "+": "=", "{": "[", "}": "]", "|": "\\",
                 ":": ";", '"': "'", "<": ",", ">": ".", "?": "/",
                 "~": "`"}


def matching_combo(combos, pressed: set, just_pressed: str):
    """Best combo to fire, or None. Pure.

    A combo fires when its key was just pressed and every modifier
    is held. Exact modifier set beats a subset match (Ctrl+Shift+R
    must not also fire a Ctrl+R bind); longest combo wins ties."""
    candidates = []
    key_variants = {just_pressed, _SHIFTED_BASE.get(just_pressed,
                                                    just_pressed)}
    held_mods = {p for p in pressed
                 if p in ("ctrl", "alt", "shift", "win")}
    for combo in combos:
        parts = combo.split("+")
        if parts[-1] not in key_variants:
            continue
        mods = set(parts[:-1])
        if mods <= held_mods:
            candidates.append((mods == held_mods, len(parts), combo))
    if not candidates:
        return None
    candidates.sort(reverse=True)
    return candidates[0][2]


class PynputHotkeyBackend:
    """Global hotkeys via a pynput keyboard Listener.

    add_hotkey(combo, callback) -> handle; remove_hotkey(handle);
    send('ctrl+c'). The listener starts on first registration and
    stops when the last hotkey is removed. Callbacks run on the
    listener thread — the overlay marshals to Tk via root.after.
    Repeat key events while a combo is held fire only once."""

    def __init__(self):
        self._bindings: dict[str, object] = {}  # combo -> callback
        self._pressed: set[str] = set()
        self._fired: set[str] = set()  # combos held down already
        self._listener = None
        self._lock = threading.Lock()

    # -- registration -------------------------------------------------
    def add_hotkey(self, combo: str, callback):
        with self._lock:
            self._bindings[combo] = callback
            self._ensure_listener_locked()
        return combo

    def remove_hotkey(self, handle) -> None:
        with self._lock:
            self._bindings.pop(handle, None)
            self._fired.discard(handle)
            if not self._bindings and self._listener is not None:
                try:
                    self._listener.stop()
                except Exception:  # noqa: BLE001
                    pass
                self._listener = None

    def _ensure_listener_locked(self):
        if self._listener is not None:
            return
        from pynput import keyboard as pynput_keyboard
        listener = pynput_keyboard.Listener(
            on_press=self._on_press, on_release=self._on_release)
        listener.daemon = True
        listener.start()
        self._listener = listener
        if session_type() == "wayland":
            print("[hotkeys] Wayland session: pynput sees XWayland "
                  "windows only — global hotkeys may not fire over "
                  "the game. An X11 session is the supported setup.")

    # -- events -------------------------------------------------------
    def _key_part(self, key):
        name = getattr(key, "name", None)
        char = getattr(key, "char", None)
        return normalize_key_name(name, char)

    def _on_press(self, key):
        part = self._key_part(key)
        if part is None:
            return
        with self._lock:
            already = part in self._pressed
            self._pressed.add(part)
            if already:
                return  # auto-repeat
            combo = matching_combo(list(self._bindings),
                                   set(self._pressed), part)
            if combo is None or combo in self._fired:
                return
            self._fired.add(combo)
            callback = self._bindings[combo]
        try:
            callback()
        except Exception as e:  # noqa: BLE001 - never kill listener
            print(f"[hotkeys] callback failed: {e!r}")

    def _on_release(self, key):
        part = self._key_part(key)
        if part is None:
            return
        with self._lock:
            self._pressed.discard(part)
            self._fired = {c for c in self._fired
                           if c.split("+")[-1] != part
                           and part not in c.split("+")[:-1]}

    # -- sending ------------------------------------------------------
    def send(self, combo: str) -> None:
        """Send one keystroke combo, e.g. 'ctrl+c' (the game's own
        copy-item shortcut, once per price-check press)."""
        parts = combo.split("+")
        try:
            from pynput import keyboard as pynput_keyboard
            controller = pynput_keyboard.Controller()
            keys = []
            for part in parts:
                keys.append({
                    "ctrl": pynput_keyboard.Key.ctrl,
                    "alt": pynput_keyboard.Key.alt,
                    "shift": pynput_keyboard.Key.shift,
                    "win": pynput_keyboard.Key.cmd,
                }.get(part, part))
            for key in keys:
                controller.press(key)
            time.sleep(0.03)
            for key in reversed(keys):
                controller.release(key)
            return
        except Exception as e:  # noqa: BLE001 - try xdotool
            print(f"[hotkeys] pynput send failed: {e!r}")
        xdotool = shutil.which("xdotool")
        if xdotool:
            subprocess.run([xdotool, "key", combo.replace("+", "+")],
                           check=False, timeout=5)
            return
        raise RuntimeError(
            "could not send Ctrl+C (pynput unavailable and xdotool "
            "not installed) — on Wayland this needs an X11 session")


class GlobalClickWatcher:
    """pynput mouse listener reporting button presses (x, y).

    Observe-only, for click-to-hide of scan results. X11/XWayland
    only; start() returns False (feature off, Esc still hides) when
    pynput or a display is unavailable."""

    def __init__(self, callback):
        self._callback = callback
        self._listener = None

    def start(self) -> bool:
        try:
            from pynput import mouse as pynput_mouse
            listener = pynput_mouse.Listener(on_click=self._on_click)
            listener.daemon = True
            listener.start()
            self._listener = listener
            print("[auto-hide] click watcher active "
                  "(scan results hide on click)")
            return True
        except Exception as e:  # noqa: BLE001 - feature stays off
            print(f"[auto-hide] click watcher unavailable: {e!r} "
                  "(click-to-hide off; Esc still works)")
            return False

    def _on_click(self, x, y, _button, pressed):
        if pressed:
            try:
                self._callback(int(x), int(y))
            except Exception:  # noqa: BLE001 - never kill listener
                pass


# --------------------------------------------------------------------------
# Clipboard + click-through
# --------------------------------------------------------------------------

def read_clipboard(root=None) -> str:
    """Clipboard text: Tk first (X11/XWayland selection), then
    wl-paste (Wayland) / xclip / xsel when installed."""
    if root is not None:
        try:
            text = root.clipboard_get()
            if text:
                return text
        except Exception:  # noqa: BLE001 - fall through to tools
            pass
    for argv in (["wl-paste", "--no-newline"],
                 ["xclip", "-selection", "clipboard", "-o"],
                 ["xsel", "--clipboard", "--output"]):
        exe = shutil.which(argv[0])
        if not exe:
            continue
        try:
            out = subprocess.run([exe] + argv[1:], check=False,
                                 timeout=2, capture_output=True,
                                 text=True)
            if out.returncode == 0 and out.stdout:
                return out.stdout
        except Exception:  # noqa: BLE001 - try next tool
            continue
    return ""


def make_click_through(win) -> bool:
    """Best-effort X11 input-shape: empty input region so clicks
    pass through a label pill to the game. False when unavailable
    (Wayland / no python-xlib) — pills then block only their own
    small rectangle and Esc/click-to-hide still clears them."""
    try:
        from Xlib import X, display
        from Xlib.ext import shape
        dpy = display.Display()
        try:
            window = dpy.create_resource_object(
                "window", int(win.winfo_id()))
            # python-xlib: (operation, kind, ordering, x, y, rects);
            # empty rectangle list = no input region = click-through.
            window.shape_rectangles(
                shape.SO.Set, shape.SK.Input, X.Unsorted, 0, 0, [])
            # Also the WM frame, when there is one (overrideredirect
            # usually bypasses it, but belt and braces).
            try:
                parent = window.query_tree().parent
                root = dpy.screen().root
                if parent is not None and parent.id != root.id:
                    parent.shape_rectangles(
                        shape.SO.Set, shape.SK.Input, X.Unsorted,
                        0, 0, [])
            except Exception:  # noqa: BLE001 - client window done
                pass
            dpy.sync()
            return True
        finally:
            dpy.close()
    except Exception:  # noqa: BLE001 - labels still draw
        return False
