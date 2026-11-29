#!/bin/bash
# Kamera-Rekorder-Dienst beenden und entfernen.
# Aufnahmen, Einstellungen und Protokolle bleiben erhalten.
# Mit --passwoerter-loeschen werden zusätzlich die Kamera-Passwörter aus dem
# Schlüsselbund entfernt.
set -euo pipefail

LABEL="local.kamera-rekorder"
DATA_DIR="${KAMERA_REKORDER_HOME:-$HOME/KameraRekorder}"
TARGET="$HOME/Library/LaunchAgents/$LABEL.plist"
SERVICE="${KR_KEYCHAIN_SERVICE:-KameraRekorder}"
DOMAIN="gui/$(id -u)"

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
rm -f "$TARGET"
echo "Dienst beendet und entfernt."

if [ "${1:-}" = "--passwoerter-loeschen" ]; then
    if [ -f "$DATA_DIR/config.json" ]; then
        /usr/bin/python3 -c 'import json,sys
for c in json.load(open(sys.argv[1])).get("cameras", []):
    print(c.get("id", ""))' "$DATA_DIR/config.json" | while read -r cid; do
            [ -n "$cid" ] || continue
            /usr/bin/security delete-generic-password -a "$cid" -s "$SERVICE" >/dev/null 2>&1 || true
        done
        echo "Kamera-Passwörter aus dem Schlüsselbund entfernt."
    fi
fi

echo "Aufnahmen, Einstellungen und Protokolle bleiben in: $DATA_DIR"
echo "(Aufnahmen auf externen Festplatten bleiben ebenfalls erhalten.)"
