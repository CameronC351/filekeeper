#!/bin/bash
# FileKeeper installer for macOS and Linux.
#
#   ./install.sh               install (or upgrade) and run guided setup
#   ./install.sh --no-setup    install only
#   ./install.sh --yes         don't ask before adding ~/.local/bin to your PATH
#
# Installs into its own virtual environment; nothing is installed system-wide.
# Override locations with FILEKEEPER_INSTALL_DIR and FILEKEEPER_BIN_DIR.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${FILEKEEPER_INSTALL_DIR:-$HOME/.local/share/filekeeper}"
BIN_DIR="${FILEKEEPER_BIN_DIR:-$HOME/.local/bin}"
VENV="$INSTALL_DIR/venv"
RUN_SETUP=1
ASSUME_YES=0

for arg in "$@"; do
  case "$arg" in
    --no-setup) RUN_SETUP=0 ;;
    --yes|-y) ASSUME_YES=1 ;;
    -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
info() { printf '  %s\n' "$*"; }
die()  { printf '\033[31mError:\033[0m %s\n' "$*" >&2; exit 1; }
ask()  {  # ask "question" -> 0 for yes
  if [ "$ASSUME_YES" = 1 ]; then return 0; fi
  if [ ! -t 0 ]; then return 1; fi
  printf '%s [Y/n] ' "$1"; read -r reply
  case "$reply" in [nN]*) return 1 ;; *) return 0 ;; esac
}

case "$(uname -s)" in
  Darwin|Linux) ;;
  *) die "FileKeeper's installer supports macOS and Linux. On Windows, use WSL." ;;
esac

bold "Installing FileKeeper"

# ---------------------------------------------------------------- Python 3.11+
find_python() {
  local candidates=(python3.14 python3.13 python3.12 python3.11 python3
    /opt/homebrew/bin/python3 /usr/local/bin/python3)
  for dir in /Library/Frameworks/Python.framework/Versions/3.1[1-9]/bin; do
    [ -x "$dir/python3" ] && candidates+=("$dir/python3")
  done
  for py in "${candidates[@]}"; do
    if command -v "$py" >/dev/null 2>&1 &&
       "$py" -c 'import sys, venv, ensurepip; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
      command -v "$py"
      return 0
    fi
  done
  return 1
}

PYTHON="$(find_python || true)"
if [ -z "$PYTHON" ]; then
  echo "FileKeeper needs Python 3.11 or newer."
  if [ "$(uname -s)" = Darwin ] && command -v brew >/dev/null 2>&1 && ask "Install it now with Homebrew (brew install python)?"; then
    brew install python
    PYTHON="$(find_python || true)"
  fi
  [ -n "$PYTHON" ] || die "Install Python from https://www.python.org/downloads/ (macOS) or your package manager (e.g. sudo apt install python3 python3-venv), then run ./install.sh again."
fi
info "Python: $PYTHON ($("$PYTHON" -c 'import sys; print(sys.version.split()[0])'))"

# ---------------------------------------------------------------- virtualenv
mkdir -p "$INSTALL_DIR"
chmod 700 "$INSTALL_DIR"
"$PYTHON" -m venv --clear "$VENV" || die "Could not create a virtual environment in $VENV"
"$VENV/bin/python" -m pip install --quiet --upgrade pip
info "Installing FileKeeper and its libraries (keyring, anthropic, msal, requests)…"
"$VENV/bin/python" -m pip install --quiet "$SRC_DIR" || die "pip could not install FileKeeper"

mkdir -p "$BIN_DIR"
ln -sf "$VENV/bin/filekeeper" "$BIN_DIR/filekeeper"
info "Command: $BIN_DIR/filekeeper"

# ---------------------------------------------------------------- PATH
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *)
    case "${SHELL##*/}" in
      zsh) RC="$HOME/.zshrc" ;;
      bash) if [ "$(uname -s)" = Darwin ]; then RC="$HOME/.bash_profile"; else RC="$HOME/.bashrc"; fi ;;
      *) RC="$HOME/.profile" ;;
    esac
    LINE="export PATH=\"$BIN_DIR:\$PATH\""
    if grep -qsF "$LINE" "$RC"; then
      :
    elif ask "Add $BIN_DIR to your PATH in $RC so 'filekeeper' works in new terminals?"; then
      printf '\n# Added by FileKeeper\n%s\n' "$LINE" >> "$RC"
      info "Updated $RC (open a new terminal window to pick it up)."
    else
      info "Add this line to your shell profile to use the 'filekeeper' command:"
      info "  $LINE"
    fi
    ;;
esac

# Refresh background jobs after an upgrade so they point at this install.
if "$VENV/bin/filekeeper" schedule status 2>/dev/null | grep -qv "not installed"; then
  "$VENV/bin/filekeeper" schedule install >/dev/null 2>&1 || true
fi

bold "FileKeeper is installed."
if [ "$RUN_SETUP" = 1 ]; then
  if [ -t 0 ]; then
    echo
    "$VENV/bin/filekeeper" setup
  else
    info "Run '$BIN_DIR/filekeeper setup' to connect your accounts."
  fi
else
  info "Next: run 'filekeeper setup' to connect your email and OneDrive."
fi
