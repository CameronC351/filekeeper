#!/bin/sh
# Installs FileKeeper for the current user (no root needed). Run it from the unpacked folder.
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
DEST="${FILEKEEPER_HOME:-$HOME/.local/share/FileKeeper-app}"
BIN="$HOME/.local/bin"
mkdir -p "$DEST" "$BIN" "$HOME/.local/share/applications" "$HOME/.local/share/icons"
rm -rf "$DEST"; mkdir -p "$DEST"
cp -R "$HERE/FileKeeper/." "$DEST/"
ln -sf "$DEST/FileKeeper" "$BIN/filekeeper"
cp "$HERE/filekeeper.png" "$HOME/.local/share/icons/filekeeper.png"
cat > "$HOME/.local/share/applications/filekeeper.desktop" <<DESK
[Desktop Entry]
Type=Application
Name=FileKeeper
Comment=Safely saves email attachments into folders
Exec=$DEST/FileKeeper
Icon=$HOME/.local/share/icons/filekeeper.png
Terminal=false
Categories=Office;Utility;
DESK
echo "FileKeeper is installed. Open it from your applications menu, or run: filekeeper"
case ":$PATH:" in *":$BIN:"*) ;; *) echo "Note: add $BIN to your PATH to use the 'filekeeper' command." ;; esac
