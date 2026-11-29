# Kamera-Rekorder

Ein kleiner Dienst für macOS: Er nimmt RTSP-Kameras (z. B. DoorBird-Türstationen) rund um die Uhr
auf, löscht alte Aufnahmen automatisch und zeigt im Browser unter **http://localhost:8642** an, ob
alles läuft. Dort werden auch Kameras, Speicherort und Aufbewahrung eingestellt.

Das Video wird unverändert gespeichert, **ohne Ton**, in Abschnitten von 10 Minuten
(MP4-Dateien, die auch nach einem Stromausfall lesbar bleiben und in QuickTime abspielbar sind).

> **English summary:** A small, dependency-free 24/7 recorder for RTSP cameras on macOS
> (tested with DoorBird door stations on an Apple-silicon Mac mini). Pure Python standard
> library + ffmpeg, video is stream-copied without audio into 10-minute MP4 segments, old
> recordings are deleted by age / total size / free space, camera passwords live in the macOS
> Keychain and never appear in logs or API responses. A local web UI (German) shows status and
> settings. Runs as a LaunchAgent (`bash install.sh`). Licensed under MIT.

## Voraussetzungen

- macOS (getestet auf Apple Silicon), Python 3.9 oder neuer – Apples `/usr/bin/python3`
  (Xcode-Befehlszeilenwerkzeuge) reicht. Es wird **nur die Standardbibliothek** benutzt, kein pip.
- `ffmpeg` und `ffprobe`, z. B. über Homebrew: `brew install ffmpeg`
  (Standardpfad `/opt/homebrew/bin`, anders über `KR_FFMPEG` / `KR_FFPROBE`).

## Wo liegen die Daten?

Im Ordner `~/KameraRekorder` (anders über die Umgebungsvariable `KAMERA_REKORDER_HOME`):

| Was | Wo |
|---|---|
| Einstellungen (ohne Passwörter) | `config.json` |
| Aufnahmen (Standard) | `Aufnahmen/<Kamera>/<JJJJ-MM-TT>/<HH-MM-SS>.mp4` |
| Ereignisse (was ist passiert) | `logs/ereignisse.jsonl` |
| Technisches Protokoll | `logs/rekorder.log` |

Die Kamera-Passwörter liegen im macOS-Schlüsselbund (Eintrag „KameraRekorder“).

## Starten und Beenden

Als Dienst, der beim Anmelden automatisch startet und nach einem Absturz neu startet:

```
bash install.sh      # einrichten und starten
bash uninstall.sh    # beenden und entfernen (Aufnahmen und Einstellungen bleiben)
bash uninstall.sh --passwoerter-loeschen   # zusätzlich die Kamera-Passwörter aus dem Schlüsselbund löschen
```

Damit der Dienst nach einem Neustart des Mac von selbst läuft, muss die **automatische Anmeldung**
des Benutzers eingeschaltet sein (der Dienst läuft in der Benutzersitzung, weil er den
Schlüsselbund braucht).

Zum Ausprobieren ohne Dienst, im Terminal:

```
cd app
/usr/bin/python3 -m rekorder        # beenden mit Strg+C
```

## Externe Festplatte als Speicherort

Wird eine externe Festplatte als Speicherort gewählt, liegen die Aufnahmen dort im gewählten
Ordner. In jedem Speicherort liegt eine Datei `.kamera-rekorder` – nur wo sie vorhanden ist,
löscht der Rekorder alte Aufnahmen.

Ist die Festplatte abgezogen, wartet die Aufnahme standardmäßig, statt auf die interne SSD zu
schreiben, und läuft weiter, sobald die Platte wieder da ist. Mit
`"storage": {"fallback_internal": true}` in `config.json` nimmt der Rekorder stattdessen solange
intern (`~/KameraRekorder/Aufnahmen`) auf und kehrt von selbst auf die Platte zurück.

**macOS-Erlaubnis „Wechseldatenträger“:** Ein Dienst darf nur mit dieser Erlaubnis auf externe
Platten schreiben. Apples `/usr/bin/python3` taucht in der Liste unter Systemeinstellungen ›
Datenschutz & Sicherheit › Dateien und Ordner nicht auf und wird abgewiesen. Für eine externe
Platte deshalb ein eigenes Python verwenden (z. B. von python.org oder über
[uv](https://github.com/astral-sh/uv)), ihm die Erlaubnis geben und es beim Einrichten angeben:

```
KR_PYTHON=/pfad/zu/python3 bash install.sh
```

Der Rekorder prüft vor dem Aufnehmen mit einer Probe-Datei, ob er wirklich schreiben darf, und
zeigt es in der Oberfläche an, wenn macOS das verweigert.

## Benachrichtigungen (optional)

Geht der Rekorder in den Ausweichbetrieb (Platte nicht erreichbar) oder kehrt er auf die Platte
zurück, kann er eine Nachricht an einen Webhook schicken – z. B. einen eigenen Mail-Dienst,
Home Assistant, n8n oder ntfy. Gesendet wird per POST ein JSON
`{"subject": …, "text": …, "html": …}`. Einschalten beim Einrichten:

```
KR_NOTIFY_URL=https://example.com/hook \
KR_NOTIFY_TOKEN_FILE=~/.kamera-rekorder-token \
bash install.sh
```

`KR_NOTIFY_TOKEN_FILE` ist optional; das Token wird als `Authorization: Bearer <Token>` gesendet,
oder unter einem anderen Header-Namen über `KR_NOTIFY_HEADER`. Ohne `KR_NOTIFY_URL` werden keine
Nachrichten verschickt.

## Wichtiger Hinweis zum Passwort

Das Aufnahmeprogramm ffmpeg bekommt die Kamera-Adresse mit Benutzername und Passwort beim Start
übergeben. Dadurch ist das Kamera-Passwort **in der Prozessliste sichtbar** (z. B. mit `ps`
oder in der Aktivitätsanzeige) – für jeden, der auf diesem Mac angemeldet ist. Der Rekorder
selbst schreibt das Passwort nie in Protokolle, Ereignisse oder Antworten der Weboberfläche.
Am besten für die Aufnahme einen eigenen Kamera-Benutzer verwenden, der nur das Live-Bild
sehen darf.

## Erlaubnis „Lokales Netzwerk“

macOS lässt Programme nur mit Erlaubnis auf Geräte im eigenen Netzwerk zugreifen. Dem
Aufnahmeprogramm ffmpeg kann man diese Erlaubnis nicht geben (es taucht in den Einstellungen gar
nicht auf). Deshalb baut der Rekorder selbst (das Programm „Python“) die Verbindung zur Kamera auf
und reicht die Daten intern an ffmpeg weiter. Beim ersten Start fragt macOS eventuell, ob „Python“
auf das lokale Netzwerk zugreifen darf – bitte erlauben. Steht bei allen Kameras „Nicht
erreichbar (kein Weg zur Kamera im Netzwerk)“, obwohl sie in der Kamera-App funktionieren, unter
Systemeinstellungen › Datenschutz & Sicherheit › Lokales Netzwerk „Python“ einschalten.

## Für Entwickler

Tests: `/usr/bin/python3 -m unittest discover -s tests -v` (im Projektordner).
Künstliche Kamera für Tests: `tools/testkamera.py` (Adresse `tcp://127.0.0.1:<port>`, nur mit
`KR_ALLOW_TEST_URLS=1`). Oberfläche mit Beispieldaten ohne echte Kameras: `tools/mock_api.py`.
Passwörter in einer Datei statt im Schlüsselbund: `KR_SECRETS=file` (nur für Tests).
Die ursprüngliche Spezifikation steht in [SPEC.md](SPEC.md).

## Bekannte Grenzen

- Die Oberfläche ist nur auf diesem Mac erreichbar (http://localhost:8642), nicht von anderen
  Geräten, und nur auf Deutsch.
- Der Dienst läuft als LaunchAgent, also erst nach der Anmeldung des Benutzers.
- Bei der Zeitumstellung im Herbst wird die doppelte Stunde (2–3 Uhr) überschrieben, weil die
  Dateinamen die Ortszeit tragen.
- Kein Ton (bewusst), keine Bewegungserkennung, keine Wiedergabe in der Oberfläche.

## Lizenz

MIT – siehe [LICENSE](LICENSE).
