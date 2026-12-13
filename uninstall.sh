#!/bin/bash
# Remove FileKeeper.
#
#   ./uninstall.sh           stop background runs and remove the program; keep settings
#   ./uninstall.sh --purge   also delete settings, history, logs and stored passwords
#
# Your saved attachments and backup folders are never touched.
set -euo pipefail

INSTALL_DIR="${FILEKEEPER_INSTALL_DIR:-$HOME/.local/share/filekeeper}"
BIN_DIR="${FILEKEEPER_BIN_DIR:-$HOME/.local/bin}"
VENV="$INSTALL_DIR/venv"
PURGE=""
[ "${1:-}" = "--purge" ] && PURGE="--purge"

if [ -x "$VENV/bin/filekeeper" ]; then
  FILEKEEPER_UNINSTALLING=1 "$VENV/bin/filekeeper" uninstall $PURGE
else
  echo "FileKeeper's program files are already gone; removing any leftover schedule files."
  for task in mail backup; do
    if [ "$(uname -s)" = Darwin ]; then
      launchctl bootout "gui/$(id -u)/com.filekeeper.$task" 2>/dev/null || true
      rm -f "$HOME/Library/LaunchAgents/com.filekeeper.$task.plist"
    elif command -v systemctl >/dev/null 2>&1; then
      systemctl --user disable --now "filekeeper-$task.timer" 2>/dev/null || true
      rm -f "$HOME/.config/systemd/user/filekeeper-$task.timer" "$HOME/.config/systemd/user/filekeeper-$task.service"
    fi
  done
fi

rm -rf "$VENV"
if [ -L "$BIN_DIR/filekeeper" ]; then rm -f "$BIN_DIR/filekeeper"; fi
rmdir "$INSTALL_DIR" 2>/dev/null || true

echo "FileKeeper removed."
if [ -z "$PURGE" ]; then
  echo "Settings are still in ~/.config/filekeeper (run ./uninstall.sh --purge to delete them)."
fi
