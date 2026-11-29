"""config.json: defaults, loading, validation and atomic saving."""

import copy
import json
import os
import re
import threading
import urllib.parse

from .util import atomic_write_json

CONFIG_VERSION = 1
MAX_CAMERAS = 16


class ValidationError(Exception):
    """User-facing (German) validation error, optionally bound to a field."""

    def __init__(self, message, field=None, status=400):
        Exception.__init__(self, message)
        self.message = message
        self.field = field
        self.status = status


def default_home():
    return os.environ.get("KAMERA_REKORDER_HOME") or os.path.join(os.path.expanduser("~"), "KameraRekorder")


def default_storage_path(home):
    return os.path.join(home, "Aufnahmen")


def default_config(home):
    return {
        "version": CONFIG_VERSION,
        "web": {"host": "127.0.0.1", "port": 8642},
        # fallback_internal: fehlt der gewählte Speicherort (externe Platte), intern
        # unter default_storage_path weiter aufnehmen und melden (KR_NOTIFY_URL), statt zu warten.
        "storage": {"path": default_storage_path(home), "fallback_internal": False},
        "retention": {
            "max_age_enabled": True, "max_age_days": 7,
            "min_free_gb": 10,
            "max_total_enabled": True, "max_total_gb": 50,
        },
        "segment_seconds": 600,
        "cameras": [],
    }


def allow_test_urls():
    return os.environ.get("KR_ALLOW_TEST_URLS") == "1"


# ---------------------------------------------------------------- validators

def _is_bool(v):
    return isinstance(v, bool)


def _is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v  # not NaN


def validate_int(value, lo, hi, field, message):
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if not isinstance(value, int) or isinstance(value, bool) or not (lo <= value <= hi):
        raise ValidationError(message, field)
    return value


def validate_number(value, lo, hi, field, message):
    if not _is_number(value) or not (lo <= value <= hi):
        raise ValidationError(message, field)
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value


RETENTION_FIELDS = ("max_age_enabled", "max_age_days", "min_free_gb", "max_total_enabled", "max_total_gb")


def validate_retention(data, current=None):
    """Validate a (partial) retention dict, return the complete new dict."""
    if not isinstance(data, dict):
        raise ValidationError("Ungültige Anfrage.")
    unknown = [k for k in data if k not in RETENTION_FIELDS]
    if unknown:
        raise ValidationError("Unbekanntes Feld: {}".format(unknown[0]), unknown[0])
    result = dict(current or default_config("/")["retention"])
    result.update(data)
    for key in ("max_age_enabled", "max_total_enabled"):
        if not _is_bool(result[key]):
            raise ValidationError("Bitte Ein oder Aus wählen.", key)
    result["max_age_days"] = validate_int(
        result["max_age_days"], 1, 3650, "max_age_days",
        "Bitte eine ganze Zahl von 1 bis 3650 Tagen eingeben.")
    result["min_free_gb"] = validate_number(
        result["min_free_gb"], 1, 10000, "min_free_gb",
        "Bitte eine Zahl von 1 bis 10000 GB eingeben.")
    result["max_total_gb"] = validate_number(
        result["max_total_gb"], 1, 100000, "max_total_gb",
        "Bitte eine Zahl von 1 bis 100000 GB eingeben.")
    return result


def validate_segment_seconds(value):
    return validate_int(value, 10, 3600, "segment_seconds",
                        "Die Abschnittslänge muss zwischen 10 und 3600 Sekunden liegen.")


_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def validate_name(name):
    if not isinstance(name, str):
        raise ValidationError("Bitte einen Namen eingeben.", "name")
    name = name.strip()
    if not (1 <= len(name) <= 60):
        raise ValidationError("Der Name muss 1 bis 60 Zeichen lang sein.", "name")
    if _CONTROL.search(name):
        raise ValidationError("Der Name enthält ungültige Zeichen.", "name")
    return name


def validate_username(username):
    if username is None:
        return ""
    if not isinstance(username, str):
        raise ValidationError("Ungültiger Benutzername.", "username")
    username = username.strip()
    if len(username) > 128 or _CONTROL.search(username):
        raise ValidationError("Der Benutzername ist zu lang oder enthält ungültige Zeichen.", "username")
    return username


def validate_password(password):
    if password is None:
        return ""
    if not isinstance(password, str):
        raise ValidationError("Ungültiges Passwort.", "password")
    if len(password) > 256 or _CONTROL.search(password):
        raise ValidationError("Das Passwort ist zu lang oder enthält ungültige Zeichen "
                              "(z. B. einen Zeilenumbruch).", "password")
    return password


NETWORK_SCHEMES = ("rtsp", "rtsps", "tcp", "udp", "http")


def validate_url(url):
    if not isinstance(url, str) or not url.strip():
        raise ValidationError("Bitte die Adresse der Kamera eingeben (beginnt mit rtsp://).", "url")
    url = url.strip()
    if len(url) > 1000 or _CONTROL.search(url) or " " in url:
        raise ValidationError("Die Adresse enthält ungültige Zeichen (z. B. Leerzeichen).", "url")
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        raise ValidationError("Die Adresse ist ungültig.", "url")
    scheme = parts.scheme.lower()
    allowed = ["rtsp", "rtsps"]
    if allow_test_urls():
        allowed += ["tcp", "udp", "http", "file"]
    if scheme not in allowed:
        raise ValidationError("Die Adresse muss mit rtsp:// oder rtsps:// beginnen.", "url")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise ValidationError("Benutzername und Passwort bitte nicht in die Adresse schreiben, "
                              "sondern in die eigenen Felder eintragen.", "url")
    if scheme in NETWORK_SCHEMES:
        if not parts.hostname:
            raise ValidationError("In der Adresse fehlt die IP-Adresse oder der Name der Kamera.", "url")
        try:
            parts.port  # raises ValueError for an invalid port
        except ValueError:
            raise ValidationError("Die Portnummer in der Adresse ist ungültig.", "url")
    elif scheme == "file":
        if not parts.path:
            raise ValidationError("Die Adresse ist ungültig.", "url")
    return url


_UMLAUTS = {"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss"}


def derive_folder(name, existing):
    """Folder name from camera name: only [A-Za-z0-9_-], unique among ``existing``."""
    text = "".join(_UMLAUTS.get(ch, ch) for ch in name)
    text = re.sub(r"[^A-Za-z0-9_-]+", "-", text)
    text = re.sub(r"-{2,}", "-", text).strip("-_")[:40]
    if not text:
        text = "Kamera"
    lowered = {e.lower() for e in existing}
    candidate = text
    n = 2
    while candidate.lower() in lowered:
        candidate = "{}-{}".format(text, n)
        n += 1
    return candidate


FOLDER_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ID_RE = re.compile(r"^cam-[0-9a-f]{6,32}$")


def new_camera_id(existing_ids):
    while True:
        cid = "cam-" + os.urandom(3).hex()
        if cid not in existing_ids:
            return cid


def normalize_config(raw, home):
    """Merge a loaded config with the defaults; drop invalid cameras/values."""
    cfg = default_config(home)
    if not isinstance(raw, dict):
        return cfg
    web = raw.get("web")
    if isinstance(web, dict):
        if isinstance(web.get("host"), str) and web["host"]:
            cfg["web"]["host"] = web["host"]
        port = web.get("port")
        if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
            cfg["web"]["port"] = port
    storage = raw.get("storage")
    if isinstance(storage, dict) and isinstance(storage.get("path"), str) and storage["path"]:
        cfg["storage"]["path"] = storage["path"]
    if isinstance(storage, dict) and isinstance(storage.get("fallback_internal"), bool):
        cfg["storage"]["fallback_internal"] = storage["fallback_internal"]
    retention = raw.get("retention")
    if isinstance(retention, dict):
        for key in RETENTION_FIELDS:
            if key in retention:
                try:
                    cfg["retention"] = validate_retention({key: retention[key]}, cfg["retention"])
                except ValidationError:
                    pass
    try:
        cfg["segment_seconds"] = validate_segment_seconds(raw.get("segment_seconds", 600))
    except ValidationError:
        pass
    cams = []
    seen_ids, seen_folders = set(), set()
    for cam in raw.get("cameras") or []:
        if not isinstance(cam, dict):
            continue
        cid, folder = cam.get("id"), cam.get("folder")
        if not (isinstance(cid, str) and ID_RE.match(cid) and isinstance(folder, str) and FOLDER_RE.match(folder)):
            continue
        if cid in seen_ids or folder.lower() in seen_folders:
            continue
        name = cam.get("name") if isinstance(cam.get("name"), str) and cam.get("name").strip() else folder
        url = cam.get("url") if isinstance(cam.get("url"), str) else ""
        cams.append({
            "id": cid, "name": name[:60], "folder": folder, "url": url,
            "username": cam.get("username") if isinstance(cam.get("username"), str) else "",
            "enabled": cam.get("enabled") if isinstance(cam.get("enabled"), bool) else True,
        })
        seen_ids.add(cid)
        seen_folders.add(folder.lower())
    cfg["cameras"] = cams
    return cfg


class ConfigStore:
    """Holds the config in memory; every change is written atomically."""

    def __init__(self, home):
        self.home = home
        self.path = os.path.join(home, "config.json")
        self._lock = threading.RLock()
        self.created = False
        self._cfg = self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            cfg = default_config(self.home)
            self.created = True
            atomic_write_json(self.path, cfg)
            return cfg
        except ValueError:
            # Keep the broken file for inspection, start with defaults.
            broken = self.path + ".defekt"
            os.replace(self.path, broken)
            cfg = default_config(self.home)
            self.created = True
            atomic_write_json(self.path, cfg)
            return cfg
        return normalize_config(raw, self.home)

    def get(self):
        with self._lock:
            return copy.deepcopy(self._cfg)

    def update(self, fn):
        """Apply ``fn(cfg_copy)`` and save. ``fn`` may raise ValidationError."""
        with self._lock:
            cfg = copy.deepcopy(self._cfg)
            result = fn(cfg)
            atomic_write_json(self.path, cfg)
            self._cfg = cfg
            return result

    def camera(self, cid):
        with self._lock:
            for cam in self._cfg["cameras"]:
                if cam["id"] == cid:
                    return dict(cam)
        return None
