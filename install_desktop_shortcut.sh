#!/usr/bin/env bash
# Install a "Drive Manager" shortcut on the Linux Mint desktop and in
# the application menu. Re-run any time the project folder moves.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
APPS_DIR="$HOME/.local/share/applications"
mkdir -p "$DESKTOP_DIR" "$APPS_DIR"

write_entry() {
  local target="$1"
  cat > "$target" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=Drive Manager
Comment=Organize Google Drive accounts (audit, plan, execute, undo)
Exec=$ROOT/drive_manager.sh
Path=$ROOT
Icon=drive-harddisk
Terminal=false
Categories=Utility;
Keywords=Google Drive;organize;files;
EOF
  chmod +x "$target"
  # Mint/Nemo marks desktop icons trusted via gio metadata; best effort.
  if command -v gio >/dev/null 2>&1; then
    gio set "$target" metadata::trusted true 2>/dev/null || true
  fi
  echo "installed: $target"
}

write_entry "$DESKTOP_DIR/Drive Manager.desktop"
write_entry "$APPS_DIR/drive-manager.desktop"

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database "$APPS_DIR" 2>/dev/null || true
fi
echo "Done. Double-click 'Drive Manager' on your desktop to launch it."
