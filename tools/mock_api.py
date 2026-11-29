#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""Schein-API fuer die Web-Oberflaeche des Kamera-Rekorders (nur Standardbibliothek, Python 3.9).

Start:   python3 tools/mock_api.py --port 18650 --scenario mixed
Umschalten zur Laufzeit:
    curl -X POST localhost:18650/mock/scenario -H 'Content-Type: application/json' -d '{"scenario":"all_ok"}'
    oder im Browser: http://localhost:18650/mock/set?scenario=all_ok
    Liste:           GET /mock/scenario

Szenarien: all_ok, mixed, storage_down, empty, validation, down, hang
Testhilfen: Speicherpfad mit "schreibgeschuetzt" im Namen wird abgelehnt (nicht beschreibbar).
"""
import argparse
import json
import mimetypes
import os
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.realpath(os.path.join(HERE, "..", "app", "web"))
MAX_BODY = 64 * 1024
HOME_DIR = "/Users/demo"
DEFAULT_PATH = HOME_DIR + "/KameraRekorder/Aufnahmen"
EXT_PATH = "/Volumes/Aufnahmen/KameraRekorder"
SYSTEM_PREFIXES = ("/System", "/Library", "/private", "/usr", "/bin", "/etc", "/var", "/Applications")

STATES = {
    "recording": ("ok", "Nimmt auf", "Die Kamera liefert Bilder, alles wird gespeichert."),
    "connecting": ("warn", "Verbindet …", "Die Verbindung zur Kamera wird gerade aufgebaut."),
    "retrying": ("warn", "Neuer Versuch", "Die Verbindung wurde unterbrochen. Nächster Versuch um {t} Uhr."),
    "auth_failed": ("error", "Anmeldung abgelehnt",
                    "Die Kamera hat Benutzername oder Passwort abgelehnt. Bitte unter „Bearbeiten“ prüfen und das Passwort neu eingeben. Nächster Versuch um {t} Uhr."),
    "unreachable": ("error", "Nicht erreichbar",
                    "Die Kamera antwortet nicht. Bitte prüfen, ob sie eingeschaltet und im Netzwerk erreichbar ist. Nächster Versuch um {t} Uhr."),
    "error": ("error", "Fehler",
              "Die Kamera liefert keine lesbaren Bilder. Bitte die Adresse unter „Bearbeiten“ prüfen."),
    "no_password": ("warn", "Passwort fehlt",
                    "Für diese Kamera ist ein Benutzername, aber kein Passwort hinterlegt. Bitte unter „Bearbeiten“ das Passwort eintragen."),
    "disabled": ("off", "Ausgeschaltet", "Diese Kamera ist ausgeschaltet und nimmt nichts auf."),
    "waiting_storage": ("error", "Wartet auf Speicherort",
                        "Die Aufnahme ist pausiert, weil der Speicherort nicht verfügbar ist."),
}


def now():
    return datetime.now().astimezone()


def iso(dt):
    return dt.isoformat(timespec="seconds") if dt else None


def plural(n, one, many):
    return "%d %s" % (n, one if n == 1 else many)


def de_num(x, digits=1):
    s = ("%." + str(digits) + "f") % x
    s = s.rstrip("0").rstrip(".") if "." in s else s
    return s.replace(".", ",")


def gb(nbytes):
    return de_num(nbytes / 1e9, 1) + " GB"


def num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class ApiError(Exception):
    def __init__(self, status, message, field=None):
        Exception.__init__(self, message)
        self.status = status
        self.message = message
        self.field = field


class Mock(object):
    def __init__(self, scenario):
        self.lock = threading.RLock()
        self.started = time.time()
        self.scenario = None
        self.set_scenario(scenario)

    # ------------------------------------------------------------ Szenarien
    def set_scenario(self, name):
        if name not in SCENARIOS:
            raise ApiError(400, "Unbekanntes Szenario. Verfügbar: " + ", ".join(sorted(SCENARIOS)))
        with self.lock:
            self.scenario = name
            self.mode = "normal"        # normal | down | hang
            self.force_errors = False
            self.storage_path = DEFAULT_PATH
            self.storage_available = True
            self.storage_problem = None
            self.retention = {"max_age_enabled": True, "max_age_days": 7, "min_free_gb": 10,
                              "max_total_enabled": True, "max_total_gb": 50}
            self.cameras = []
            self.events = []
            self.last_cleanup = {"at": iso(now() - timedelta(seconds=40)), "deleted_files": 0,
                                 "freed_bytes": 0, "text": "Nichts zu löschen"}
            SCENARIOS[name](self)
            if self.cameras:
                self.event("info", None, "Dienst gestartet", ago=7 * 3600 + 120)

    def make_cam(self, name, ip, state="recording", username="abcdef0001", password="geheim", enabled=True,
                 since_s=7800, url=None):
        folder = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-") or "Kamera"
        return {
            "id": "cam-" + uuid.uuid4().hex[:6], "name": name, "folder": folder,
            "url": url or "rtsp://192.168.1.%s:554/mpeg/media.amp" % ip,
            "username": username, "password": password, "enabled": enabled, "state": state,
            "since": now() - timedelta(seconds=since_s), "retry_in": 420,
            "interruptions": 0, "rec_bytes": int(9.4e9 + len(name) * 4.1e8), "bitrate": 1450 + len(name) * 20,
            "video": {"codec": "h264", "width": 1280, "height": 720, "fps": 12.0},
            "pending_until": None, "pending_state": None,
        }

    def event(self, level, camera_id, text, ago=0):
        self.events.insert(0, {"at": iso(now() - timedelta(seconds=ago)), "level": level,
                               "camera_id": camera_id, "text": text})
        self.events.sort(key=lambda e: e["at"], reverse=True)
        del self.events[500:]

    # ------------------------------------------------------------ Status
    def effective(self, cam):
        t = time.time()
        if cam["pending_until"] and t >= cam["pending_until"]:
            cam["state"] = cam["pending_state"]
            cam["since"] = now()
            cam["pending_until"] = None
        if not cam["enabled"]:
            return "disabled"
        if not self.storage_available:
            return "waiting_storage"
        if cam["pending_until"]:
            return "connecting"
        return cam["state"]

    def cam_status(self, cam):
        state = self.effective(cam)
        level, text, detail = STATES[state]
        retry = None
        if "{t}" in detail:
            retry = now() + timedelta(seconds=cam["retry_in"])
            detail = detail.replace("{t}", retry.strftime("%H:%M"))
        rec = state == "recording"
        wobble = 1 + 0.04 * ((int(time.time()) // 3) % 5 - 2) / 2
        since = cam["since"]
        return {
            "id": cam["id"], "name": cam["name"], "folder": cam["folder"], "url": cam["url"],
            "username": cam["username"], "enabled": cam["enabled"], "has_password": bool(cam["password"]),
            "state": state, "level": level, "state_text": text, "detail": detail,
            "since": iso(since), "connected_since": iso(since) if rec else None,
            "last_data_at": iso(now() - timedelta(seconds=int(time.time()) % 3)) if rec else
            (iso(now() - timedelta(minutes=14)) if state in ("retrying", "unreachable", "auth_failed") else None),
            "next_retry_at": iso(retry), "bitrate_kbps": int(cam["bitrate"] * wobble) if rec else None,
            "current_file": "%s/%s/%s.mp4" % (cam["folder"], now().strftime("%Y-%m-%d"),
                                              now().strftime("%H-%M-%S")) if rec else None,
            "recordings_bytes": cam["rec_bytes"], "interruptions_24h": cam["interruptions"],
            "video": dict(cam["video"]) if rec or state in ("retrying", "waiting_storage") else None,
        }

    def retention_text(self):
        r = self.retention
        limits = []
        if r["max_total_enabled"]:
            limits.append("mehr als %s GB belegt sind" % de_num(r["max_total_gb"]))
        limits.append("weniger als %s GB frei sind" % de_num(r["min_free_gb"]))
        if r["max_age_enabled"]:
            return "Aufnahmen werden nach %s gelöscht – früher, wenn %s." % (
                plural(r["max_age_days"], "Tag", "Tagen"), " oder ".join(limits))
        return ("Es gibt keine Altersgrenze: Aufnahmen bleiben, bis %s – dann werden die ältesten "
                "überschrieben." % " oder ".join(limits))

    def status(self):
        with self.lock:
            cams = [self.cam_status(c) for c in self.cameras]
            n = now()
            total = 494e9
            rec_bytes = sum(c["rec_bytes"] for c in self.cameras)
            other = 181e9
            free = total - other - rec_bytes
            bpd = sum(c["bitrate_kbps"] or 0 for c in cams) * 125 * 86400
            r = self.retention
            usable = free - r["min_free_gb"] * 1e9 + rec_bytes
            if r["max_total_enabled"]:
                usable = min(usable, r["max_total_gb"] * 1e9)
            ext = self.storage_path.startswith("/Volumes/")
            avail = self.storage_available
            storage = {
                "path": self.storage_path, "available": avail, "problem": self.storage_problem,
                "is_external": ext, "volume_name": self.storage_path.split("/")[2] if ext else "Macintosh HD",
                "disk_total_bytes": int(total) if avail else None, "disk_free_bytes": int(free) if avail else None,
                "recordings_bytes": rec_bytes if self.cameras else 0,
                "recordings_files": int(rec_bytes / 109e6) if self.cameras else 0,
                "oldest_recording": iso((n - timedelta(days=6, hours=14)).replace(minute=0, second=0)) if self.cameras else None,
                "newest_recording": iso(n.replace(minute=(n.minute // 10) * 10, second=0)) if self.cameras and avail else None,
                "bytes_per_day_estimate": int(bpd) if bpd else None,
                "days_capacity_estimate": round(max(usable, 0) / bpd, 1) if bpd and avail else None,
            }
            return {
                "version": "1.0.0", "now": iso(n), "uptime_seconds": int(time.time() - self.started),
                "overall": self.overall(cams), "storage": storage, "retention": dict(r),
                "retention_text": self.retention_text(), "last_cleanup": dict(self.last_cleanup),
                "cameras": cams,
            }

    def overall(self, cams):
        if not self.storage_available:
            return {"level": "error", "text": "Der Speicherort ist nicht verfügbar – es wird nichts aufgenommen"}
        if not cams:
            return {"level": "warn", "text": "Es ist noch keine Kamera eingerichtet"}
        on = [c for c in cams if c["enabled"]]
        if not on:
            return {"level": "warn", "text": "Alle Kameras sind ausgeschaltet – es wird nichts aufgenommen"}
        errs = [c for c in on if c["level"] == "error"]
        warns = [c for c in on if c["level"] == "warn"]
        if errs:
            extra = len(errs) + len(warns) - 1
            t = "%s: %s" % (errs[0]["name"], errs[0]["state_text"])
            if extra:
                t += " (und %s)" % plural(extra, "weiteres Problem", "weitere Probleme")
            return {"level": "error", "text": t}
        if warns:
            return {"level": "warn", "text": "%s: %s" % (warns[0]["name"], warns[0]["state_text"])}
        if len(on) == len(cams):
            return {"level": "ok", "text": "Alle %d Kameras nehmen auf" % len(on) if len(on) > 1 else "Die Kamera nimmt auf"}
        return {"level": "ok", "text": "%s, %d ausgeschaltet" % (plural(len(on), "Kamera nimmt auf", "Kameras nehmen auf"), len(cams) - len(on))}

    # ------------------------------------------------------------ Validierung
    def validate_name(self, v, skip_id=None):
        if not isinstance(v, str) or not (1 <= len(v.strip()) <= 60):
            raise ApiError(400, "Der Name muss aus 1 bis 60 Zeichen bestehen.", "name")
        for c in self.cameras:
            if c["id"] != skip_id and c["name"].lower() == v.strip().lower():
                raise ApiError(400, "Es gibt schon eine Kamera mit diesem Namen.", "name")
        return v.strip()

    def validate_url(self, v):
        if not isinstance(v, str) or not v.strip():
            raise ApiError(400, "Bitte die Adresse der Kamera eintragen.", "url")
        v = v.strip()
        m = re.match(r"^([A-Za-z][A-Za-z0-9+.-]*)://([^/?#]*)", v)
        if not m:
            raise ApiError(400, "Die Adresse muss mit rtsp:// beginnen, zum Beispiel rtsp://192.168.1.31:554/mpeg/media.amp", "url")
        if "@" in m.group(2):
            raise ApiError(400, "Benutzername und Passwort bitte in die eigenen Felder eintragen.", "url")
        if m.group(1).lower() not in ("rtsp", "rtsps"):
            raise ApiError(400, "Die Adresse muss mit rtsp:// oder rtsps:// beginnen.", "url")
        if not m.group(2):
            raise ApiError(400, "In der Adresse fehlt der Name oder die Nummer der Kamera im Netzwerk.", "url")
        return v

    def validate_text(self, v, field, label, maxlen=200):
        if not isinstance(v, str) or len(v) > maxlen:
            raise ApiError(400, "%s ist ungültig." % label, field)
        return v.strip() if field == "username" else v

    def forced(self, kind, body):
        """Szenario 'validation': jede Schreibaktion scheitert mit einer Feldmeldung."""
        if kind == "camera":
            for f, msg in (("name", "Dieser Name ist leider nicht erlaubt (Testfehler)."),
                           ("url", "Diese Adresse wurde vom Testdienst abgelehnt."),
                           ("username", "Dieser Benutzername wurde vom Testdienst abgelehnt."),
                           ("password", "Dieses Passwort wurde vom Testdienst abgelehnt.")):
                if f in body:
                    raise ApiError(400, msg, f)
            raise ApiError(400, "Die Angaben sind nicht gültig (Testfehler ohne Feld).")
        if kind == "retention":
            raise ApiError(400, "Der Wert ist im Test grundsätzlich ungültig.", "max_age_days")
        if kind == "storage":
            raise ApiError(400, "Dieser Ordner wurde vom Testdienst abgelehnt.", "path")
        raise ApiError(500, "Das hat nicht geklappt. Bitte später noch einmal versuchen.")

    # ------------------------------------------------------------ Aktionen
    def find(self, cid):
        for c in self.cameras:
            if c["id"] == cid:
                return c
        raise ApiError(404, "Diese Kamera gibt es nicht (mehr).")

    def settle(self, cam, state):
        cam["pending_until"] = time.time() + 5
        cam["pending_state"] = state
        cam["since"] = now()

    def camera_create(self, body):
        with self.lock:
            if self.force_errors:
                self.forced("camera", body)
            name = self.validate_name(body.get("name"))
            url = self.validate_url(body.get("url"))
            user = self.validate_text(body.get("username", ""), "username", "Der Benutzername", 100)
            pw = body.get("password", "")
            if not isinstance(pw, str) or len(pw) > 200:
                raise ApiError(400, "Das Passwort ist ungültig.", "password")
            enabled = body.get("enabled", True)
            if not isinstance(enabled, bool):
                raise ApiError(400, "Ein/Aus muss ja oder nein sein.", "enabled")
            if len(self.cameras) >= 8:
                raise ApiError(400, "Es sind höchstens 8 Kameras möglich.")
            cam = self.make_cam(name, "0", username=user, password=pw, enabled=enabled, url=url, since_s=0)
            cam["rec_bytes"] = 0
            final = "no_password" if (user and not pw) else "recording"
            self.cameras.append(cam)
            self.settle(cam, final)
            self.event("info", cam["id"], "Kamera „%s“ hinzugefügt" % name)
            return self.status()

    def camera_update(self, cid, body):
        with self.lock:
            cam = self.find(cid)
            if self.force_errors:
                self.forced("camera", body)
            allowed = {"name", "url", "username", "enabled", "password", "clear_password"}
            for k in body:
                if k not in allowed:
                    raise ApiError(400, "Unbekanntes Feld: %s" % k, k)
            reconnect = False
            if "name" in body:
                cam["name"] = self.validate_name(body["name"], cid)
            if "url" in body:
                url = self.validate_url(body["url"])
                reconnect = reconnect or url != cam["url"]
                cam["url"] = url
            if "username" in body:
                u = self.validate_text(body["username"], "username", "Der Benutzername", 100)
                reconnect = reconnect or u != cam["username"]
                cam["username"] = u
            if "enabled" in body:
                if not isinstance(body["enabled"], bool):
                    raise ApiError(400, "Ein/Aus muss ja oder nein sein.", "enabled")
                reconnect = reconnect or (body["enabled"] and not cam["enabled"])
                cam["enabled"] = body["enabled"]
            pw = body.get("password")
            if pw is not None:
                if not isinstance(pw, str) or len(pw) > 200:
                    raise ApiError(400, "Das Passwort ist ungültig.", "password")
                if pw:
                    cam["password"] = pw
                    reconnect = True
            if body.get("clear_password") is True:
                cam["password"] = ""
                reconnect = True
            if reconnect:
                final = "no_password" if (cam["username"] and not cam["password"]) else "recording"
                self.settle(cam, final)
            self.event("info", cid, "Einstellungen der Kamera „%s“ geändert" % cam["name"])
            return self.status()

    def camera_delete(self, cid):
        with self.lock:
            cam = self.find(cid)
            if self.force_errors:
                self.forced("other", {})
            self.cameras.remove(cam)
            self.event("info", None, "Kamera „%s“ entfernt (Aufnahmen bleiben erhalten)" % cam["name"])
            return self.status()

    def camera_restart(self, cid):
        with self.lock:
            cam = self.find(cid)
            if self.force_errors:
                self.forced("other", {})
            if not cam["enabled"]:
                raise ApiError(409, "Die Kamera ist ausgeschaltet. Bitte zuerst unter „Bearbeiten“ einschalten.")
            nxt = "recording" if cam["state"] in ("retrying", "connecting", "recording") else cam["state"]
            self.settle(cam, nxt)
            self.event("info", cid, "Neu verbinden angefordert")
            return self.status()

    def cleanup(self):
        with self.lock:
            if self.force_errors:
                self.forced("other", {})
            if not self.storage_available:
                raise ApiError(409, "Der Speicherort ist nicht verfügbar, deshalb kann nicht aufgeräumt werden.")
            freed = 1.8e9 if self.cameras else 0
            files = 12 if self.cameras else 0
            for c in self.cameras:
                c["rec_bytes"] = max(0, int(c["rec_bytes"] - freed / len(self.cameras)))
            text = ("%d Aufnahmen gelöscht (%s)" % (files, gb(freed))) if files else "Nichts zu löschen"
            self.last_cleanup = {"at": iso(now()), "deleted_files": files, "freed_bytes": int(freed), "text": text}
            if files:
                self.event("info", None, text)
            return self.status()

    def open_folder(self, body):
        with self.lock:
            if self.force_errors:
                self.forced("other", {})
            cid = body.get("camera_id")
            if cid is not None:
                self.find(cid)
            if not self.storage_available:
                raise ApiError(409, "Der Speicherort ist nicht verfügbar.")
            return self.status()

    def retention_put(self, body):
        with self.lock:
            if self.force_errors:
                self.forced("retention", body)
            keys = ["max_age_enabled", "max_age_days", "min_free_gb", "max_total_enabled", "max_total_gb"]
            for k in keys:
                if k not in body:
                    raise ApiError(400, "Es fehlt eine Angabe.", k)
            for k in ("max_age_enabled", "max_total_enabled"):
                if not isinstance(body[k], bool):
                    raise ApiError(400, "Ein/Aus muss ja oder nein sein.", k)
            d = body["max_age_days"]
            if not num(d) or int(d) != d or not (1 <= d <= 3650):
                raise ApiError(400, "Bitte eine ganze Zahl von 1 bis 3650 Tagen eingeben.", "max_age_days")
            m = body["min_free_gb"]
            if not num(m) or not (1 <= m <= 10000):
                raise ApiError(400, "Bitte eine Zahl von 1 bis 10000 GB eingeben.", "min_free_gb")
            t = body["max_total_gb"]
            if not num(t) or not (1 <= t <= 100000):
                raise ApiError(400, "Bitte eine Zahl von 1 bis 100000 GB eingeben.", "max_total_gb")
            self.retention = {"max_age_enabled": body["max_age_enabled"], "max_age_days": int(d),
                              "min_free_gb": m, "max_total_enabled": body["max_total_enabled"], "max_total_gb": t}
            self.event("info", None, "Aufbewahrung geändert")
            return self.status()

    def volumes(self):
        with self.lock:
            locs = [{"label": "Dieser Mac (Standard)", "path": DEFAULT_PATH, "volume_name": "Macintosh HD",
                     "is_external": False, "total_bytes": 494000000000, "free_bytes": 313000000000}]
            for name, tot, free in (("Aufnahmen", 2000000000000, 1640000000000), ("Backup", 1000000000000, 120000000000)):
                p = "/Volumes/%s/KameraRekorder" % name
                if p == EXT_PATH and self.scenario == "storage_down":
                    continue
                locs.append({"label": "Externe Platte „%s“" % name, "path": p, "volume_name": name,
                             "is_external": True, "total_bytes": tot, "free_bytes": free})
            for l in locs:
                l["is_current"] = l["path"] == self.storage_path
            return {"locations": locs}

    def storage_put(self, body):
        with self.lock:
            if self.force_errors:
                self.forced("storage", body)
            p = body.get("path")
            if not isinstance(p, str) or not p.startswith("/"):
                raise ApiError(400, "Bitte einen vollständigen Ordnerpfad angeben, der mit / beginnt.", "path")
            p = p.rstrip("/") or "/"
            if p in ("/", HOME_DIR) or p.count("/") < 2 or any(p == s or p.startswith(s + "/") for s in SYSTEM_PREFIXES):
                raise ApiError(400, "Dieser Ordner ist als Speicherort nicht erlaubt. Bitte einen eigenen Ordner wählen.", "path")
            if p.startswith("/Volumes/"):
                vol = p.split("/")[2]
                if vol not in [l["volume_name"] for l in self.volumes()["locations"]]:
                    raise ApiError(400, "Die Platte „%s“ ist nicht angeschlossen." % vol, "path")
            if "schreibgeschuetzt" in p:
                raise ApiError(400, "In diesen Ordner kann nicht geschrieben werden.", "path")
            self.storage_path = p
            self.storage_available = True
            self.storage_problem = None
            self.event("info", None, "Speicherort geändert: %s" % p)
            return self.status()


# ---------------------------------------------------------------- Szenarien
def sc_all_ok(m):
    m.cameras = [m.make_cam("DoorBird .31", "31", since_s=7800), m.make_cam("DoorBird .32", "32", since_s=26000),
                 m.make_cam("DoorBird .33", "33", since_s=93000)]
    m.cameras[1]["interruptions"] = 1
    m.event("info", m.cameras[0]["id"], "Kamera verbunden", ago=7800)
    m.event("warn", m.cameras[1]["id"], "Verbindung abgebrochen, nach 12 Sekunden wieder verbunden", ago=26000)
    m.event("info", None, "Einstellungen geändert", ago=86400 * 2)


def sc_mixed(m):
    a = m.make_cam
    m.cameras = [
        a("Haustür", "31", "recording", since_s=7800),
        a("Garage mit einem ziemlich langen Namen für den Umbruch", "32", "no_password", password="", since_s=600),
        a("Einfahrt", "33", "connecting", since_s=4),
        a("Garten", "34", "retrying", since_s=95),
        a("Nebeneingang", "35", "auth_failed", since_s=3400),
        a("Keller", "36", "unreachable", since_s=90000),
        a("Terrasse", "37", "error", since_s=1500, url="rtsp://192.168.1.37:554/falscher/pfad"),
        a("Dachboden", "38", "recording", enabled=False, since_s=172800),
    ]
    m.cameras[3]["retry_in"] = 20
    m.cameras[3]["interruptions"] = 6
    m.cameras[5]["interruptions"] = 14
    m.event("error", m.cameras[4]["id"], "Anmeldung abgelehnt", ago=3400)
    m.event("warn", m.cameras[3]["id"], "Verbindung abgebrochen", ago=95)
    m.event("error", m.cameras[5]["id"], "Kamera nicht erreichbar", ago=90000)
    m.event("warn", None, "Es wurde 1 Aufnahme-Datei übersprungen, weil sie noch geschrieben wird", ago=200)


def sc_storage_down(m):
    sc_all_ok(m)
    m.storage_path = EXT_PATH
    m.storage_available = False
    m.storage_problem = ("Die Platte „Aufnahmen“ ist nicht angeschlossen. Bitte anschließen "
                         "– die Aufnahme geht danach automatisch weiter.")
    m.event("error", None, "Speicherort nicht verfügbar", ago=300)


def sc_empty(m):
    m.cameras = []


def sc_validation(m):
    sc_all_ok(m)
    m.force_errors = True


def sc_down(m):
    sc_all_ok(m)
    m.mode = "down"


def sc_hang(m):
    sc_all_ok(m)
    m.mode = "hang"


SCENARIOS = {"all_ok": sc_all_ok, "mixed": sc_mixed, "storage_down": sc_storage_down, "empty": sc_empty,
             "validation": sc_validation, "down": sc_down, "hang": sc_hang}

CAM_PATH = re.compile(r"^/api/cameras/([^/]+)(/restart)?$")


class Handler(BaseHTTPRequestHandler):
    server_version = "MockKamera/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    # -- Hilfen
    def send_json(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def read_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "Ungültige Anfrage.")
        if n > MAX_BODY:
            raise ApiError(413, "Die Anfrage ist zu groß.")
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise ApiError(400, "Die Anfrage ist kein gültiges JSON.")
        if not isinstance(body, dict):
            raise ApiError(400, "Die Anfrage muss ein JSON-Objekt sein.")
        return body

    def guard(self):
        port = self.server.server_address[1]
        hosts = ("localhost:%d" % port, "127.0.0.1:%d" % port, "[::1]:%d" % port)
        if self.headers.get("Host", "") not in hosts:
            raise ApiError(403, "Diese Adresse ist nicht erlaubt.")
        origin = self.headers.get("Origin")
        if origin and origin not in ["http://" + h for h in hosts]:
            raise ApiError(403, "Diese Anfrage kommt von einer fremden Seite und wird abgelehnt.")
        if self.command != "GET":
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                raise ApiError(415, "Die Anfrage muss als JSON gesendet werden.")
            if self.headers.get("X-Kamera-Rekorder") != "1":
                raise ApiError(403, "Der Schutz-Header fehlt. Die Anfrage wird abgelehnt.")

    # -- Verteiler
    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def do_PUT(self):
        self.dispatch()

    def do_DELETE(self):
        self.dispatch()

    def do_HEAD(self):
        self.dispatch()

    def dispatch(self):
        m = self.server.mock
        url = urlparse(self.path)
        path = url.path
        try:
            if path.startswith("/mock/"):
                return self.mock_control(url)
            if path.startswith("/api/"):
                if m.mode == "down":
                    self.close_connection = True
                    try:
                        self.connection.shutdown(2)
                    except OSError:
                        pass
                    return
                if m.mode == "hang":
                    time.sleep(30)
                    self.close_connection = True
                    return
                self.guard()
                return self.api(url)
            self.guard()
            return self.static(path)
        except ApiError as e:
            payload = {"error": e.message}
            if e.field:
                payload["field"] = e.field
            self.send_json(e.status, payload)
        except Exception as e:  # pragma: no cover
            sys.stderr.write("Fehler: %r\n" % (e,))
            self.send_json(500, {"error": "Interner Fehler im Testdienst."})

    def mock_control(self, url):
        m = self.server.mock
        if url.path == "/mock/set" and self.command == "GET":
            name = (parse_qs(url.query).get("scenario") or [""])[0]
            m.set_scenario(name)
        elif url.path == "/mock/scenario" and self.command == "POST":
            body = self.read_body()
            m.set_scenario(body.get("scenario"))
        elif url.path == "/mock/scenario" and self.command == "GET":
            pass
        else:
            raise ApiError(404, "Nicht gefunden.")
        self.send_json(200, {"current": m.scenario, "available": sorted(SCENARIOS)})

    def api(self, url):
        m = self.server.mock
        p, meth = url.path.rstrip("/"), self.command
        q = parse_qs(url.query)
        if p == "/api/status" and meth == "GET":
            return self.send_json(200, m.status())
        if p == "/api/events" and meth == "GET":
            try:
                limit = max(1, min(500, int((q.get("limit") or ["100"])[0])))
            except ValueError:
                raise ApiError(400, "Ungültige Anzahl.", "limit")
            with m.lock:
                return self.send_json(200, {"events": m.events[:limit]})
        if p == "/api/volumes" and meth == "GET":
            return self.send_json(200, m.volumes())
        if p == "/api/retention":
            if meth == "PUT":
                return self.send_json(200, m.retention_put(self.read_body()))
            raise ApiError(405, "Diese Methode ist hier nicht erlaubt.")
        if p == "/api/storage":
            if meth == "PUT":
                return self.send_json(200, m.storage_put(self.read_body()))
            raise ApiError(405, "Diese Methode ist hier nicht erlaubt.")
        if p == "/api/cameras":
            if meth == "POST":
                return self.send_json(200, m.camera_create(self.read_body()))
            raise ApiError(405, "Diese Methode ist hier nicht erlaubt.")
        if p == "/api/cleanup":
            if meth == "POST":
                self.read_body()
                return self.send_json(200, m.cleanup())
            raise ApiError(405, "Diese Methode ist hier nicht erlaubt.")
        if p == "/api/open-folder":
            if meth == "POST":
                return self.send_json(200, m.open_folder(self.read_body()))
            raise ApiError(405, "Diese Methode ist hier nicht erlaubt.")
        mm = CAM_PATH.match(p)
        if mm:
            cid, restart = mm.group(1), mm.group(2)
            if restart:
                if meth == "POST":
                    self.read_body()
                    return self.send_json(200, m.camera_restart(cid))
            elif meth == "PUT":
                return self.send_json(200, m.camera_update(cid, self.read_body()))
            elif meth == "DELETE":
                self.read_body()
                return self.send_json(200, m.camera_delete(cid))
            raise ApiError(405, "Diese Methode ist hier nicht erlaubt.")
        raise ApiError(404, "Nicht gefunden.")

    def static(self, path):
        if self.command not in ("GET", "HEAD"):
            raise ApiError(405, "Diese Methode ist hier nicht erlaubt.")
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        full = os.path.realpath(os.path.join(WEB_DIR, rel))
        if not (full == WEB_DIR or full.startswith(WEB_DIR + os.sep)) or not os.path.isfile(full):
            raise ApiError(404, "Nicht gefunden.")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    ap = argparse.ArgumentParser(description="Schein-API und Dateiserver für die Kamera-Rekorder-Oberfläche")
    ap.add_argument("--port", type=int, default=18650)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--scenario", default="mixed", choices=sorted(SCENARIOS))
    args = ap.parse_args()
    srv = Server((args.host, args.port), Handler)
    srv.mock = Mock(args.scenario)
    sys.stderr.write("Mock läuft auf http://localhost:%d  Szenario: %s\n" % (args.port, args.scenario))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
