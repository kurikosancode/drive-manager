#!/usr/bin/env bash
# Build a Linux package of Drive Manager into dist/.
#
# If PyInstaller is available, builds a one-dir app bundle and tars it.
# Otherwise falls back to a source tarball (needs system python3 with
# google-api-python-client, PyYAML, and python3-tk on the target).
# The desktop shortcut is installed separately by
# install_desktop_shortcut.sh in the extracted/project folder.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
mkdir -p dist
OUT="dist/drive-manager-linux-$(uname -m).tar.gz"

if python3 -m PyInstaller --version >/dev/null 2>&1; then
  echo "PyInstaller found - building one-dir bundle (needs system Tk libs at runtime)..."
  python3 -m PyInstaller --noconfirm --clean \
    --distpath build/pyinstaller-dist --workpath build/pyinstaller-work \
    --name drive-manager \
    --hidden-import googleapiclient.discovery \
    --hidden-import google_auth_oauthlib.flow \
    drive_manager_gui.py
  tar -czf "$OUT" -C build/pyinstaller-dist drive-manager \
      -C "$ROOT" install_desktop_shortcut.sh 2>/dev/null || \
  tar -czf "$OUT" -C build/pyinstaller-dist drive-manager
else
  echo "PyInstaller not found - creating source tarball."
  echo "Target needs: python3, python3-tk, google-api-python-client, PyYAML"
  echo "  Mint/Debian: sudo apt install python3-tk python3-pip python3-venv"
  tar --exclude='./.git' --exclude='./.venv' --exclude='./dist' \
      --exclude='./build' --exclude='./reports' --exclude='./logs' \
      --exclude='./.idea' --exclude='*/__pycache__' --exclude='*.pyc' \
      -czf "$OUT" .
fi
echo "built: $OUT ($(du -h "$OUT" | cut -f1))"
tar -tzf "$OUT" | head -15
