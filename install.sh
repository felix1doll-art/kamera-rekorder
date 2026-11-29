#!/bin/bash
# Kamera-Rekorder als Hintergrunddienst (LaunchAgent) einrichten und starten.
# Aufruf:  ./install.sh
# Optional: KAMERA_REKORDER_HOME=/anderer/Ordner ./install.sh
#           KR_PYTHON=/pfad/zu/python3 ./install.sh
#           KR_NOTIFY_URL=https://… [KR_NOTIFY_TOKEN_FILE=…] [KR_NOTIFY_HEADER=…] ./install.sh
set -euo pipefail

LABEL="local.kamera-rekorder"
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$PROJECT_DIR/app"
TEMPLATE="$PROJECT_DIR/launchd/$LABEL.plist.template"
DATA_DIR="${KAMERA_REKORDER_HOME:-$HOME/KameraRekorder}"
FFMPEG="${KR_FFMPEG:-/opt/homebrew/bin/ffmpeg}"
FFPROBE="${KR_FFPROBE:-/opt/homebrew/bin/ffprobe}"
AGENTS_DIR="$HOME/Library/LaunchAgents"
TARGET="$AGENTS_DIR/$LABEL.plist"
# Python: Standard ist Apples /usr/bin/python3. Für Aufnahmen auf eine externe Platte ein anderes
# Python (z. B. von python.org oder uv) über KR_PYTHON angeben – Apples Python lässt sich die
# macOS-Erlaubnis „Wechseldatenträger“ nicht geben (siehe README).
PYTHON="${KR_PYTHON:-/usr/bin/python3}"

fehler() { echo "Fehler: $*" >&2; exit 1; }

[ "$(uname -s)" = "Darwin" ] || fehler "Nur für macOS."
[ -x "$PYTHON" ] || fehler "$PYTHON fehlt (Xcode-Befehlszeilenwerkzeuge installieren)."
[ -x "$FFMPEG" ] || fehler "ffmpeg nicht gefunden: $FFMPEG"
[ -x "$FFPROBE" ] || fehler "ffprobe nicht gefunden: $FFPROBE"
[ -f "$APP_DIR/rekorder/__main__.py" ] || fehler "Programmdateien fehlen in $APP_DIR"
[ -f "$TEMPLATE" ] || fehler "Vorlage fehlt: $TEMPLATE"
case "$DATA_DIR" in /*) ;; *) fehler "KAMERA_REKORDER_HOME muss ein vollständiger Pfad sein." ;; esac

mkdir -p "$DATA_DIR/logs" "$AGENTS_DIR"

# Platzhalter ersetzen (XML-sicher, auch bei Leerzeichen oder & im Pfad).
"$PYTHON" - "$TEMPLATE" "$TARGET.tmp" "$APP_DIR" "$DATA_DIR" "$FFMPEG" "$FFPROBE" "$PYTHON" <<'PY'
import os
import sys
from xml.sax.saxutils import escape
src, dst, app, data, ffmpeg, ffprobe, python = sys.argv[1:8]
text = open(src, encoding="utf-8").read()
for key, value in (("__APP_DIR__", app), ("__DATA_DIR__", data),
                   ("__FFMPEG__", ffmpeg), ("__FFPROBE__", ffprobe), ("__PYTHON__", python)):
    text = text.replace(key, escape(value))
# Benachrichtigungen (optional) an den Dienst weiterreichen
extra = "".join("<key>{}</key>\n        <string>{}</string>\n        ".format(k, escape(os.environ[k]))
                for k in ("KR_NOTIFY_URL", "KR_NOTIFY_TOKEN_FILE", "KR_NOTIFY_HEADER") if os.environ.get(k))
text = text.replace("<key>PATH</key>", extra + "<key>PATH</key>", 1)
open(dst, "w", encoding="utf-8").write(text)
PY
/usr/bin/plutil -lint "$TARGET.tmp" >/dev/null || fehler "Erzeugte plist ist ungültig."
mv "$TARGET.tmp" "$TARGET"

DOMAIN="gui/$(id -u)"
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$TARGET"
launchctl enable "$DOMAIN/$LABEL"

PORT="$("$PYTHON" -c 'import json,sys
try:
    print(json.load(open(sys.argv[1]))["web"]["port"])
except Exception:
    print(8642)' "$DATA_DIR/config.json")"

echo "Kamera-Rekorder ist eingerichtet und gestartet."
echo "Bedienoberfläche: http://localhost:$PORT"
echo "Daten und Protokolle: $DATA_DIR"
