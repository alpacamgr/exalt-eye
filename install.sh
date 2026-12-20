#!/usr/bin/env bash
# Exalt Eye — Linux alpha installer (Python venv + pip deps).
# System packages (Tkinter + Tesseract) are NOT installed by this
# script; it checks for them and prints the distro command.
set -euo pipefail
cd "$(dirname "$0")"

missing=0
if ! python3 -c "import tkinter" 2>/dev/null; then
  echo "Missing: Tkinter (python3-tk). Install one of:"
  echo "  Debian/Ubuntu:  sudo apt install python3-tk python3-venv"
  echo "  Fedora:         sudo dnf install python3-tkinter"
  echo "  Arch:           sudo pacman -S tk"
  missing=1
fi
if ! command -v tesseract >/dev/null 2>&1; then
  echo "Missing: tesseract binary (OCR). Install one of:"
  echo "  Debian/Ubuntu:  sudo apt install tesseract-ocr"
  echo "  Fedora:         sudo dnf install tesseract"
  echo "  Arch:           sudo pacman -S tesseract"
  missing=1
fi
if [ "$missing" -ne 0 ]; then
  echo "Install the system packages above, then re-run ./install.sh"
  exit 1
fi

python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
echo
echo "Done. Start Exalt Eye with:  ./run.sh"
echo "PoE2 (Heroic/Wine/Steam) must be Borderless/Windowed Fullscreen."
echo "X11 session recommended — see README.md for Wayland limits."
