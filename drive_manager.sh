#!/usr/bin/env bash
# Launcher for the Drive Manager GUI (used by the desktop shortcut).
cd "$(dirname "$0")" || exit 1
if [ -x .venv/bin/python ]; then
  exec .venv/bin/python drive_manager_gui.py "$@"
else
  exec python3 drive_manager_gui.py "$@"
fi
