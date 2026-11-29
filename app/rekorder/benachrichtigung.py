"""Benachrichtigungen zum Ausweichbetrieb (externe Platte weg / wieder da).

Standardmäßig aus. Zum Einschalten eine Webhook-Adresse setzen, an die der Rekorder per POST
ein JSON {"subject": …, "text": …, "html": …} schickt (z. B. ein eigener Mail-Dienst,
Home Assistant, n8n, ntfy …):

    KR_NOTIFY_URL          Adresse des Webhooks (https://…)
    KR_NOTIFY_TOKEN_FILE   optional: Datei mit einem geheimen Token
    KR_NOTIFY_HEADER       optional: Name des Headers für das Token (Standard „Authorization“,
                           dann wird „Bearer <Token>“ gesendet; sonst das Token unverändert)

Abschalten (z. B. Tests): KR_MAIL=0.
"""

import json
import logging
import os
import time
import urllib.request

log = logging.getLogger("rekorder.mail")


def _token_header():
    datei = os.environ.get("KR_NOTIFY_TOKEN_FILE")
    if not datei:
        return {}
    with open(os.path.expanduser(datei)) as fh:
        token = fh.read().strip()
    name = os.environ.get("KR_NOTIFY_HEADER") or "Authorization"
    return {name: "Bearer " + token if name.lower() == "authorization" else token}


def senden(betreff, zeilen):
    url = os.environ.get("KR_NOTIFY_URL", "").strip()
    if os.environ.get("KR_MAIL") == "0" or not url:
        log.info("Benachrichtigung nicht eingerichtet (KR_NOTIFY_URL): %s", betreff)
        return True
    try:
        headers = {"Content-Type": "application/json"}
        headers.update(_token_header())
    except OSError:
        log.error("Token-Datei für Benachrichtigungen nicht lesbar (KR_NOTIFY_TOKEN_FILE)")
        return False
    daten = {"subject": betreff, "text": "\n".join(zeilen),
             "html": "<p>" + "</p><p>".join(zeilen) + "</p>"}
    req = urllib.request.Request(url, data=json.dumps(daten).encode("utf-8"), method="POST", headers=headers)
    for versuch in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                if 200 <= r.status < 300:
                    log.info("Benachrichtigung gesendet: %s", betreff)
                    return True
        except Exception as exc:  # noqa: BLE001
            log.warning("Benachrichtigung nicht gesendet (Versuch %d): %s", versuch + 1, type(exc).__name__)
        time.sleep(20 * (versuch + 1))
    return False


def _zeit(ts):
    return time.strftime("%d.%m. %H:%M", time.localtime(ts)) + " Uhr"


def text_weg(d):
    return ("Kamera-Rekorder: Festplatte nicht erreichbar – Aufnahme läuft intern weiter", [
        "Der Kamera-Rekorder kann seit {} nicht auf den gewählten Speicherort schreiben: {}".format(
            _zeit(d["seit"]), d.get("grund") or "unbekannter Grund"),
        "Gewählter Speicherort: {}".format(d.get("ziel")),
        "Damit nichts verloren geht, nimmt er solange intern auf diesem Mac auf ({}).".format(d.get("intern")),
        "Sobald die Festplatte wieder angeschlossen ist, nimmt er automatisch wieder dort auf und meldet sich.",
        "Übersicht: http://localhost:8642 (auf diesem Mac)",
    ])


def text_zurueck(d, jetzt):
    dauer = int(jetzt - d.get("seit", jetzt))
    dauer_text = "{} min".format(max(1, dauer // 60)) if dauer < 7200 else "{:.1f} h".format(dauer / 3600)
    return ("Kamera-Rekorder: Festplatte wieder da", [
        "Seit {} nimmt der Kamera-Rekorder wieder auf den gewählten Speicherort auf ({}).".format(
            _zeit(jetzt), d.get("ziel")),
        "Ausweichbetrieb dauerte etwa {}. Die Aufnahmen aus dieser Zeit liegen intern im "
        "Ausweichordner und werden dort nach der eingestellten Aufbewahrung gelöscht.".format(dauer_text),
    ])


def zustand_lesen(pfad):
    try:
        with open(pfad) as fh:
            z = json.load(fh)
        return z if isinstance(z, dict) else {}
    except (OSError, ValueError):
        return {}


def zustand_schreiben(pfad, z):
    tmp = pfad + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(z, fh)
    os.replace(tmp, pfad)
