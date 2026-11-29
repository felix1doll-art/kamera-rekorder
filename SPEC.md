# Kamera-Rekorder – Spezifikation Stufe 1

Ein kleiner Dienst für einen Mac (Apple Silicon), der mehrere RTSP-Kameras
(z. B. DoorBird-Türstationen) rund um die Uhr aufnimmt, alte Aufnahmen automatisch löscht und
eine lokale Web-Oberfläche zum Ansehen des Zustands und zum Einstellen bietet. Zielgruppe sind
auch Nutzer ohne Entwicklerkenntnisse: alle sichtbaren Texte auf Deutsch, verständlich, ohne
Fachjargon.

> Dies ist die ursprüngliche Spezifikation, nach der die erste Fassung gebaut wurde. Später
> dazugekommen sind u. a. der Ausweichbetrieb (`storage.fallback_internal`) und die optionalen
> Benachrichtigungen (siehe README).

## 1. Rahmenbedingungen (verbindlich)

- Laufzeit: `/usr/bin/python3` = **Python 3.9.6**, **nur Standardbibliothek**. Kein pip, kein venv.
  Keine Syntax neuer als 3.9 (kein `match`, kein `X | Y` in Laufzeit-Annotationen).
- Aufnahme mit `/opt/homebrew/bin/ffmpeg` (Version 9.1), Analyse mit `/opt/homebrew/bin/ffprobe`.
  Pfade konfigurierbar über Umgebungsvariablen `KR_FFMPEG`, `KR_FFPROBE`.
- Nichts installieren (kein brew, kein launchctl während der Entwicklung), keine Zugriffe auf die
  echten Kameras (192.168.1.x), nichts außerhalb des Projektordners schreiben
  (Ausnahme: temporäre Testverzeichnisse über `tempfile`).
- Video wird **unverändert kopiert** (`-c:v copy`), **ohne Ton** (`-an`, bewusst: keine Tonaufnahme).
- Passwörter dürfen **nie** in Logs, Ereignissen, API-Antworten, Fehlermeldungen oder Testausgaben
  erscheinen. Jede Zeile aus ffmpeg wird vor dem Speichern bereinigt (siehe 5.4).

## 2. Projektstruktur

```
kamera-rekorder/
  SPEC.md
  README.md                 (Backend, deutsch, kurz)
  app/
    rekorder/               (Backend)  Start: python3 -m rekorder   (cwd = app/)
    web/                    (Frontend) index.html, app.js, style.css – statisch, keine externen Ressourcen
  tests/                    (Backend)  python3 -m unittest discover -s tests
  tools/
    mock_api.py             (Frontend) liefert app/web + Schein-API für die UI-Entwicklung
    testkamera.py           (Backend)  künstliche Videoquelle für Tests
  install.sh, uninstall.sh  (Backend)
  launchd/local.kamera-rekorder.plist.template (Backend)
```

Zuständigkeit ist strikt getrennt: Der Frontend-Agent schreibt nur `app/web/*` und `tools/mock_api.py`,
der Backend-Agent alles andere. `SPEC.md` ändert keiner; Abweichungswünsche in den Abschlussbericht.

## 3. Datenverzeichnis

`KAMERA_REKORDER_HOME` (Standard `~/KameraRekorder`):

```
config.json          Einstellungen (ohne Passwörter), atomar schreiben (tmp + os.replace)
logs/rekorder.log    technisches Log, rotierend (5 × 2 MB)
logs/ereignisse.jsonl  Ereignisprotokoll (rotieren bei 5 MB, 1 Vorgänger behalten)
Aufnahmen/           Standard-Speicherort, solange keine externe Platte gewählt ist
```

### 3.1 config.json

```json
{
  "version": 1,
  "web": {"host": "127.0.0.1", "port": 8642},
  "storage": {"path": "<HOME>/Aufnahmen"},
  "retention": {
    "max_age_enabled": true,  "max_age_days": 7,
    "min_free_gb": 10,
    "max_total_enabled": true, "max_total_gb": 50
  },
  "segment_seconds": 600,
  "cameras": [
    {"id": "cam-1a2b3c", "name": "DoorBird .31", "folder": "DoorBird-31",
     "url": "rtsp://192.168.1.31:554/mpeg/media.amp", "username": "abcdef0001", "enabled": true}
  ]
}
```

- Fehlt die Datei, wird sie mit obigen Standardwerten und leerer Kameraliste angelegt.
- `id`: beim Anlegen erzeugt, unveränderlich. `folder`: beim Anlegen aus dem Namen abgeleitet
  (nur `[A-Za-z0-9_-]`, eindeutig), bleibt beim Umbenennen gleich.
- `url` enthält **keine** Zugangsdaten (beim Speichern ablehnen, wenn `user:pass@` enthalten ist –
  Meldung: Benutzername und Passwort bitte in die eigenen Felder eintragen).
  Erlaubte Schemata: `rtsp`, `rtsps`; zusätzlich für Tests `tcp`, `udp`, `http`, `file`, wenn
  Umgebungsvariable `KR_ALLOW_TEST_URLS=1` gesetzt ist.
- Grenzen: `max_age_days` 1–3650 (ganzzahlig), `min_free_gb` 1–10000, `max_total_gb` 1–100000,
  `segment_seconds` 10–3600, Name 1–60 Zeichen.

### 3.2 Passwörter

Modul `rekorder/secrets.py` mit zwei Backends, Auswahl über `KR_SECRETS` (`keychain` = Standard, `file`):

- `keychain`: macOS-Schlüsselbund über `/usr/bin/security`, Dienstname `KameraRekorder`
  (überschreibbar per `KR_KEYCHAIN_SERVICE`, Tests nutzen einen eigenen Namen und räumen auf),
  Account = Kamera-`id`. Schreiben so, dass das Passwort **nicht in der Prozessliste** steht:
  `security -i` und den Befehl `add-generic-password -U -a <id> -s <dienst> -X <hex>` über stdin senden.
  Lesen: `find-generic-password -a <id> -s <dienst> -w` (Ausgabe kann hex-kodiert zurückkommen, wenn
  Nicht-ASCII enthalten ist – korrekt behandeln). Roundtrip mit schwierigen Passwörtern testen
  (Leerzeichen, `"`, `'`, `\`, `$`, `@`, `:`, `/`, `#`, `%`, Umlaute).
- `file`: `<HOME>/secrets.json`, Modus 0600. Nur für Tests gedacht.
- Passwörter im Speicher cachen; API liefert nur `has_password: true|false`.

## 4. Aufnahmen

Ablage: `<storage.path>/<folder>/<YYYY-MM-DD>/<HH-MM-SS>.mp4` (Ortszeit, Beginn des Abschnitts).

- Im Speicherort liegt eine Markierungsdatei `.kamera-rekorder` (JSON mit Erstelldatum). Sie wird beim
  Einrichten eines Speicherorts angelegt. **Ohne diese Datei wird nie gelöscht.**
- ffmpeg-Segmentmuxer, an der Uhr ausgerichtet (`-segment_atclocktime 1`), `-reset_timestamps 1`,
  `-strftime 1`. Das Segmentformat muss auch nach einem Absturz oder Stromausfall lesbar bleiben
  (fragmentiertes MP4, z. B. `movflags=+frag_keyframe+empty_moov+default_base_moof`) und in
  QuickTime/Quick Look abspielbar sein. Mit ffprobe prüfen.
- Der Segmentmuxer legt keine Ordner an: Tagesordner für **heute und morgen** vorab anlegen und
  regelmäßig (≤ 30 s) sicherstellen, damit der Wechsel um Mitternacht funktioniert. Test dafür.
- RTSP-Eingang: `-rtsp_transport tcp`, Socket-Timeout (`-timeout`, Mikrosekunden) 15 s.
  Zugangsdaten werden URL-kodiert in die URL eingesetzt (das steht dann in der Prozessliste von ffmpeg;
  akzeptiert, in README erwähnen).
- Nur der erste Videostream (`-map 0:v:0`).

## 5. Aufnahmedienst

### 5.1 Pro Kamera ein Wächter (Thread) mit einem ffmpeg-Kindprozess

Zustände (`state`) und Anzeige (`level`):

| state | level | Bedeutung |
|---|---|---|
| `disabled` | off | Kamera ist ausgeschaltet |
| `no_password` | warn | Benutzername gesetzt, aber kein Passwort hinterlegt → **kein Verbindungsversuch** |
| `waiting_storage` | error | Speicherort nicht verfügbar → ffmpeg gestoppt |
| `connecting` | warn | Verbindung wird aufgebaut |
| `recording` | ok | Daten kommen an und werden geschrieben |
| `retrying` | warn | Verbindung abgebrochen, neuer Versuch geplant |
| `auth_failed` | error | Kamera lehnt Benutzername/Passwort ab (401) |
| `unreachable` | error | Kamera nicht erreichbar (Zeitüberschreitung, Verbindung abgelehnt, kein Weg) |
| `error` | error | sonstiger Fehler (z. B. Adresse/Pfad falsch, 404, unlesbare Daten) |

- `recording` erst, wenn die aktuelle Datei wirklich wächst. Fortschritt überwachen
  (`-progress pipe:` oder Dateigröße); **30 s ohne Fortschritt** → ffmpeg beenden, `retrying`.
- Wartezeiten: 5 → 10 → 20 → 40 → 60 s (Maximum), Rücksetzen nach 60 s stabiler Aufnahme.
  `auth_failed`: **mindestens 120 s** warten (DoorBird sperrt nach mehreren Fehlversuchen für 1 Minute),
  ab dem 3. Fehlschlag in Folge 15 Minuten. Passwort-/Adressänderung oder „Neu verbinden“ setzt zurück.
  Kameras zeitversetzt starten (≥ 2 s Abstand).
- ffmpeg sauber beenden (SIGINT/`q`, nach 5 s SIGTERM, dann SIGKILL), keine Waisen: PIDs in
  `<HOME>/logs/ffmpeg.pids` merken und beim Start übrig gebliebene Prozesse dieses Dienstes beenden
  (nur wenn die Kommandozeile zu einer eigenen Ausgabedatei passt).
- Je Kamera merken: `since` (Beginn des aktuellen Zustands), `connected_since`, `last_data_at`,
  `next_retry_at`, `bitrate_kbps` (gleitend über ~60 s aus dem Dateiwachstum), `current_file`,
  `interruptions_24h`, `video` (Codec, Breite, Höhe, fps – per ffprobe aus einem fertigen Abschnitt,
  einmal je Verbindung, nicht blockierend).
- `state_text` (kurz) und `detail` (ein bis zwei Sätze, was los ist und was der Nutzer tun kann) liefert
  das Backend fertig auf Deutsch. Beispiel `auth_failed`: „Anmeldung abgelehnt“ / „Die Kamera hat
  Benutzername oder Passwort abgelehnt. Bitte unter „Bearbeiten“ prüfen und das Passwort neu eingeben.
  Nächster Versuch um 15:07 Uhr.“

### 5.2 Speicherort prüfen (alle ≤ 10 s)

Verfügbar ist der Speicherort nur, wenn: Pfad ist absolut und ein Verzeichnis, beschreibbar,
Markierungsdatei vorhanden, und – falls der Pfad unter `/Volumes/<Name>/` liegt – `/Volumes/<Name>`
ist ein echter Einhängepunkt (`os.path.ismount`), damit bei abgezogener Platte nicht auf die interne
SSD geschrieben wird. Nicht verfügbar → alle Kameras `waiting_storage`, automatische Fortsetzung,
sobald die Platte wieder da ist. Fällt der freie Platz trotz Aufräumen unter 1 GB → Aufnahme pausieren
(`waiting_storage`, Text „Speicher voll“).

### 5.3 Aufräumen (alle 60 s und auf Anforderung)

Kandidaten sind ausschließlich reguläre Dateien (keine Symlinks, Symlinks nicht folgen) unter
`<storage.path>/<beliebiger Ordner>/<YYYY-MM-DD>/<HH-MM-SS>.mp4` (Regex streng). Ausgenommen: die
aktuell geschriebenen Dateien und alles, was in den letzten 90 s geändert wurde.
Reihenfolge nach Aufnahmezeit aus dem Pfad, über alle Kameras hinweg älteste zuerst:

1. `max_age_enabled` → alles löschen, was älter als `max_age_days` ist.
2. `max_total_enabled` → älteste löschen, bis die Summe aller Aufnahmen ≤ `max_total_gb`.
3. Immer: älteste löschen, bis auf dem Datenträger ≥ `min_free_gb` frei sind.

Danach leere Tagesordner entfernen (nicht heute/morgen). Schutz: nie löschen, wenn die Markierungsdatei
fehlt, der Speicherort `/`, das Benutzerverzeichnis selbst oder weniger als 2 Pfadebenen tief ist.
Ein Ereignis pro Lauf, der etwas gelöscht hat („12 Aufnahmen gelöscht (1,8 GB): älter als 7 Tage“).
Wenn Regel 3 greifen müsste, aber nichts Löschbares mehr da ist → Warn-Ereignis (höchstens 1× pro Stunde).
Die Löschlogik muss ohne echten Datenträger testbar sein (Funktion für „freier Platz“ injizierbar).

### 5.4 Protokoll

- Ereignisse: `{at, level: info|warn|error, camera_id|null, text}` – Ringpuffer (500) + `ereignisse.jsonl`.
  Ereignisse u. a.: Dienst gestartet, Kamera verbunden, Verbindung abgebrochen (mit Dauer der Lücke beim
  Wiederverbinden), Anmeldung abgelehnt, Speicherort nicht verfügbar/wieder da, Aufräumen, Einstellungen geändert.
- Bereinigung: aus jeder ffmpeg-Zeile `://benutzer:passwort@` per Regex entfernen **und** das bekannte
  Passwort (roh und URL-kodiert) als Zeichenkette ersetzen. Unit-Test dafür.

## 6. HTTP-Schnittstelle

Server: `ThreadingHTTPServer` auf `web.host:web.port`. Liefert `app/web/` statisch (`/` → `index.html`,
kein Pfad-Ausbruch) und die API unter `/api/`. Alle Antworten JSON (UTF-8) mit `Cache-Control: no-store`.

Schutz (Pflicht, weil die Einstellungen das Löschen steuern):
- `Host`-Header muss `localhost:<port>`, `127.0.0.1:<port>` oder `[::1]:<port>` sein → sonst 403.
- Wenn ein `Origin`-Header gesendet wird, muss er zum eigenen Ursprung passen → sonst 403.
- Alle Methoden außer GET brauchen `Content-Type: application/json` und Header `X-Kamera-Rekorder: 1`.
- Anfragekörper höchstens 64 kB.

Fehlerformat: HTTP 4xx/5xx mit `{"error": "<deutscher, für den Nutzer verständlicher Text>", "field": "<optional>"}`.
Erfolgreiche Änderungen antworten mit dem vollständigen Status (wie `GET /api/status`).

### GET /api/status

```json
{
  "version": "1.0.0",
  "now": "2026-11-24T15:04:05+01:00",
  "uptime_seconds": 1234,
  "overall": {"level": "ok|warn|error", "text": "Alle 3 Kameras nehmen auf"},
  "storage": {
    "path": "/Users/x/KameraRekorder/Aufnahmen",
    "available": true,
    "problem": null,
    "is_external": false,
    "volume_name": "Macintosh HD",
    "disk_total_bytes": 0, "disk_free_bytes": 0,
    "recordings_bytes": 0, "recordings_files": 0,
    "oldest_recording": "2026-11-20T08:00:00+01:00",
    "newest_recording": "2026-11-24T15:00:00+01:00",
    "bytes_per_day_estimate": 0,
    "days_capacity_estimate": 5.5
  },
  "retention": {"max_age_enabled": true, "max_age_days": 7, "min_free_gb": 10,
                "max_total_enabled": true, "max_total_gb": 50},
  "retention_text": "Aufnahmen werden nach 7 Tagen gelöscht – früher, wenn mehr als 50 GB belegt sind oder weniger als 10 GB frei sind.",
  "last_cleanup": {"at": "…", "deleted_files": 0, "freed_bytes": 0, "text": "Nichts zu löschen"},
  "cameras": [{
    "id": "cam-1a2b3c", "name": "DoorBird .31", "folder": "DoorBird-31",
    "url": "rtsp://192.168.1.31:554/mpeg/media.amp", "username": "abcdef0001",
    "enabled": true, "has_password": true,
    "state": "recording", "level": "ok", "state_text": "Nimmt auf", "detail": "…",
    "since": "…", "connected_since": "…", "last_data_at": "…", "next_retry_at": null,
    "bitrate_kbps": 1450, "current_file": "DoorBird-31/2026-11-24/15-00-00.mp4",
    "recordings_bytes": 0, "interruptions_24h": 0,
    "video": {"codec": "h264", "width": 1280, "height": 720, "fps": 12.0}
  }]
}
```

- Zeiten ISO 8601 mit Zeitzonen-Offset, fehlende Werte `null`.
- `overall`: `error`, sobald der Speicherort fehlt oder eine eingeschaltete Kamera `level=error` hat;
  `warn` bei `level=warn`; sonst `ok`. Text nennt das wichtigste Problem in einem Satz.
- `bytes_per_day_estimate` aus der aktuellen Summe der Datenraten; `days_capacity_estimate` = nutzbarer
  Platz (unter Beachtung von `min_free_gb` und ggf. `max_total_gb`) geteilt durch diese Schätzung; `null`,
  wenn noch keine Datenrate bekannt ist.
- Größen der Aufnahmen aus dem letzten Aufräum-Scan (≤ 60 s alt), kein Voll-Scan pro Anfrage.

### Weitere Endpunkte

| Methode, Pfad | Körper | Wirkung |
|---|---|---|
| `GET /api/events?limit=100` | – | `{"events": [...]}` neueste zuerst |
| `GET /api/volumes` | – | `{"locations": [{"label", "path", "volume_name", "is_external", "total_bytes", "free_bytes", "is_current"}]}` – Standardordner im Datenverzeichnis plus je eingehängtem Volume unter `/Volumes` (ohne Systemvolume) der Vorschlag `/Volumes/<Name>/KameraRekorder` |
| `PUT /api/retention` | die 5 Felder aus `retention` | prüfen, speichern, sofort aufräumen |
| `PUT /api/storage` | `{"path": "..."}` | Ordner anlegen falls nötig, Markierungsdatei schreiben, speichern, Aufnahmen laufen im neuen Ort weiter. Alte Aufnahmen bleiben unangetastet am alten Ort. Ablehnen: relativer Pfad, `/`, Benutzerverzeichnis selbst, Systemordner (`/System`, `/Library`, `/private`, `/usr`, `/bin`, `/etc`, `/var`, `/Applications`), nicht eingehängtes Volume, nicht beschreibbar |
| `POST /api/cameras` | `{"name", "url", "username", "password", "enabled"}` | anlegen (`username`/`password` dürfen leer sein) |
| `PUT /api/cameras/<id>` | beliebige Teilmenge von `name, url, username, enabled, password, clear_password` | ändern; `password` nur setzen, wenn nicht leer; danach neu verbinden |
| `DELETE /api/cameras/<id>` | – | Kamera und ihr Passwort entfernen, Aufnahmen bleiben (werden weiter nach den Regeln gelöscht) |
| `POST /api/cameras/<id>/restart` | `{}` | sofort neu verbinden, Wartezeiten zurücksetzen |
| `GET /api/cameras/<id>/info` | – | DoorBird: Modell, Firmware und Build der Station (fragt `bha-api/info.cgi` mit dem hinterlegten Passwort ab; nur auf Anfrage) |
| `POST /api/cleanup` | `{}` | Aufräumen jetzt |
| `POST /api/open-folder` | `{"camera_id": "<id>"}` oder `{}` | Aufnahmeordner (der Kamera bzw. gesamt) mit `/usr/bin/open` im Finder zeigen; nur Pfade innerhalb des Speicherorts |

## 7. Web-Oberfläche (`app/web/`)

Eine Seite, deutsch, ohne Build-Schritt und ohne externe Ressourcen (läuft offline), reines HTML/CSS/JS.
Hell- und Dunkelmodus (`prefers-color-scheme`), auch auf schmalem Fenster benutzbar.
Status alle 3 s neu laden; wenn der Dienst nicht antwortet, deutlich anzeigen („Der Aufnahmedienst
antwortet nicht“) statt alte Werte stehen zu lassen. Zustand nie nur über Farbe zeigen (immer Text/Symbol).

Bereiche:
1. **Kopf**: Titel „Kamera-Rekorder“, Gesamtzustand aus `overall` groß und eindeutig.
2. **Kameras**: je Kamera eine Karte – Name, Zustand (`state_text`), Erklärung (`detail`), seit wann,
   Datenrate, Auflösung, belegter Platz, Unterbrechungen in 24 h, letzte Daten. Aktionen: „Bearbeiten“
   (Name, Adresse, Benutzername, Passwort, Ein/Aus – Passwortfeld leer lassen = unverändert, anzeigen ob
   eines hinterlegt ist), „Neu verbinden“, „Aufnahmen zeigen“, „Entfernen“ (mit Rückfrage; Hinweis, dass
   Aufnahmen bleiben). „Kamera hinzufügen“. Leerer Zustand, wenn keine Kamera existiert.
3. **Speicher**: Speicherort, Balken belegt/frei, Größe der Aufnahmen, älteste Aufnahme, „reicht für
   ca. X Tage“. „Speicherort ändern“ mit den Vorschlägen aus `/api/volumes` und freier Pfadeingabe;
   Hinweis, dass vorhandene Aufnahmen am alten Ort bleiben. Problem (`storage.problem`) deutlich zeigen.
4. **Aufbewahrung**: Schalter + Zahl „Aufnahmen löschen, die älter sind als [7] Tage“; ausgeschaltet
   bedeutet: es wird gespeichert, bis der Platz knapp wird, dann werden die ältesten überschrieben.
   „Immer mindestens [10] GB frei lassen“. Schalter + Zahl „Höchstens [50] GB für Aufnahmen verwenden“.
   Darunter `retention_text` als Klartext-Zusammenfassung. Speichern mit Rückmeldung; Fehler aus `error`
   am passenden Feld (`field`) zeigen.
5. **Protokoll**: die letzten Ereignisse (Zeit, Kamera, Text), neueste oben.

Bytes als GB/MB mit deutschem Dezimalkomma, Zeiten in Ortszeit („heute 15:04“, „seit 2 Std. 10 Min.“).
