#!/bin/sh
# Installs Deck Storage Helper for the current user. No root, no downloads.
# Double-click "Install Deck Storage Helper" (it runs this with --gui), or run: sh install.sh
set -u
GUI=0
[ "${1:-}" = "--gui" ] && GUI=1
TITLE="Deck Storage Helper"
SRC="$(cd "$(dirname "$0")" && pwd)"
DATA="$HOME/.local/share/deck-storage-helper"
stop_running() {
  # Ask a running copy (recorded in instance.json) to quit; touches no other program.
  [ -f "$DATA/instance.json" ] || return 0
  python3 - "$DATA/instance.json" <<'PY' 2>/dev/null || true
import json, sys, urllib.request
d = json.load(open(sys.argv[1]))
req = urllib.request.Request("http://127.0.0.1:%d/api/quit" % int(d["port"]), data=b"{}", method="POST",
                             headers={"X-DSH-Token": d["token"], "Content-Type": "application/json"})
urllib.request.urlopen(req, timeout=3)
PY
  sleep 1
}
DEST="$DATA/app"
APPS="$HOME/.local/share/applications"

say() {
  if [ "$GUI" = 1 ] && command -v kdialog >/dev/null 2>&1; then kdialog --title "$TITLE" --msgbox "$1"
  elif [ "$GUI" = 1 ] && command -v zenity >/dev/null 2>&1; then zenity --info --title="$TITLE" --text="$1"
  else printf '%s\n' "$1"; fi
}
fail() {
  if [ "$GUI" = 1 ] && command -v kdialog >/dev/null 2>&1; then kdialog --title "$TITLE" --error "$1"
  elif [ "$GUI" = 1 ] && command -v zenity >/dev/null 2>&1; then zenity --error --title="$TITLE" --text="$1"
  else printf 'Error: %s\n' "$1" >&2; fi
  exit 1
}

for f in deck_storage_helper.py page.html window.qml uninstall.sh; do
  [ -f "$SRC/$f" ] || fail "Some of the app's files are missing. Extract the whole download first (right-click the zip, Extract, Extract archive here), then double-click Install Deck Storage Helper inside the new folder."
done
# The downloaded folder (the release zip puts the app files in an "app" folder inside it).
TOP="$SRC"
[ "$(basename "$SRC")" = "app" ] && TOP="$(dirname "$SRC")"

offer_cleanup() {
  # Offer to move the download (this folder and its zip) to the Trash. Only for the release
  # download, never for a copy of the source code, and only to the Trash, so it can be restored.
  case "$(basename "$TOP")" in DeckStorageHelper|DeckStorageHelper-v*) ;; *) return 0 ;; esac
  [ -f "$TOP/Install Deck Storage Helper.desktop" ] || return 0
  command -v gio >/dev/null 2>&1 || return 0
  ZIPS=""
  for z in "$(dirname "$TOP")"/DeckStorageHelper-v*.zip; do [ -f "$z" ] && ZIPS="$ZIPS
$(basename "$z")"; done
  kdialog --title "$TITLE" --yesno "Move the download to the Trash?

The app is installed now and doesn't need these any more:
$(basename "$TOP") folder$ZIPS" --yes-label "Move to Trash" --no-label "Keep them" || return 0
  OK=1
  gio trash "$TOP" 2>/dev/null || OK=0
  for z in "$(dirname "$TOP")"/DeckStorageHelper-v*.zip; do [ -f "$z" ] && { gio trash "$z" 2>/dev/null || OK=0; }; done
  [ "$OK" = 1 ] || kdialog --title "$TITLE" --sorry "Some of the download couldn't be moved to the Trash. It's safe to delete it yourself from $(dirname "$TOP")."
  return 0
}
command -v python3 >/dev/null 2>&1 || fail "Python 3 wasn't found. SteamOS includes it, so this is unusual."
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || fail "Python 3.9 or newer is needed."

# Stop a running copy so the new version is used next time.
stop_running

mkdir -p "$DEST" "$APPS" || fail "Couldn't create $DEST"
chmod 700 "$DATA"
cp "$SRC/deck_storage_helper.py" "$SRC/page.html" "$SRC/window.qml" "$SRC/uninstall.sh" "$DEST/" || fail "Couldn't copy the app files."
chmod 755 "$DEST/deck_storage_helper.py" "$DEST/uninstall.sh"

# The launcher is named after the window's app id so KDE shows its icon on the window and taskbar.
rm -f "$APPS/deck-storage-helper.desktop"  # name used by 0.3.0 and earlier
cat > "$APPS/deck-storage-helper.qml.desktop" <<ENTRY
[Desktop Entry]
Type=Application
Name=Deck Storage Helper
Comment=See what's using your internal storage and move things to the SD card
Exec=python3 "$DEST/deck_storage_helper.py"
Icon=drive-harddisk
Terminal=false
Categories=Utility;System;
Actions=Uninstall;

[Desktop Action Uninstall]
Name=Uninstall Deck Storage Helper
Exec=sh "$DEST/uninstall.sh" --gui
ENTRY
chmod 755 "$APPS/deck-storage-helper.qml.desktop"
if [ -d "$HOME/Desktop" ]; then
  cp "$APPS/deck-storage-helper.qml.desktop" "$HOME/Desktop/deck-storage-helper.desktop"
  chmod 755 "$HOME/Desktop/deck-storage-helper.desktop"
fi
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APPS" >/dev/null 2>&1 || true

if [ "$GUI" = 1 ] && command -v kdialog >/dev/null 2>&1; then
  OPEN=0
  kdialog --title "$TITLE" --yesno "Deck Storage Helper is installed.

From now on, open it from the Deck Storage Helper icon on your Desktop, or from the app menu (bottom-left corner) under Utilities.

Open it now?" --yes-label "Open it" --no-label "Not now" && OPEN=1
  offer_cleanup
  if [ "$OPEN" = 1 ]; then nohup python3 "$DEST/deck_storage_helper.py" >/dev/null 2>&1 & fi
else
  say "Installed. Open 'Deck Storage Helper' from the Desktop or the app menu (Desktop Mode)."
fi
