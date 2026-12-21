#!/bin/sh
# Removes Deck Storage Helper. Things you moved to the SD card stay there and keep working;
# the move log is kept so you can reinstall and move them back.
set -u
GUI=0
[ "${1:-}" = "--gui" ] && GUI=1
TITLE="Deck Storage Helper"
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

if [ "$GUI" = 1 ] && command -v kdialog >/dev/null 2>&1; then
  kdialog --title "$TITLE" --warningcontinuecancel "Remove Deck Storage Helper?

Anything you moved to the SD card stays there and keeps working. If you reinstall later, you can still move it back." || exit 0
fi

stop_running
rm -rf "$DATA/app"
rm -f "$DATA/instance.json" "$DATA/settings.json" "$HOME/.local/share/applications/deck-storage-helper.desktop" \
      "$HOME/.local/share/applications/deck-storage-helper.qml.desktop" \
      "$HOME/Desktop/deck-storage-helper.desktop"
if [ -f "$DATA/history.json" ]; then
  MSG="Deck Storage Helper was removed. Your move log was kept in $DATA so moves can still be undone after reinstalling."
else
  rmdir "$DATA" 2>/dev/null || true
  MSG="Deck Storage Helper was removed."
fi
if [ "$GUI" = 1 ] && command -v kdialog >/dev/null 2>&1; then kdialog --title "$TITLE" --msgbox "$MSG"; else echo "$MSG"; fi
