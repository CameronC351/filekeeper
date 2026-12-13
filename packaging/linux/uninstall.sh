#!/bin/sh
# Removes the app and its background jobs. Your settings and saved files are kept.
DEST="${FILEKEEPER_HOME:-$HOME/.local/share/FileKeeper-app}"
[ -x "$DEST/FileKeeper" ] && "$DEST/FileKeeper" uninstall || true
rm -rf "$DEST" "$HOME/.local/bin/filekeeper" "$HOME/.local/share/applications/filekeeper.desktop" \
       "$HOME/.local/share/icons/filekeeper.png"
echo "FileKeeper removed."
