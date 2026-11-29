"""DoorBird LAN API: read model and firmware of a station (bha-api/info.cgi).

Only called on request (GET /api/cameras/<id>/info). The password comes from the
secret store and is never logged. The answer is reduced to model, firmware and
build number. The request goes out from the Python process itself, which macOS
allows on the local network (see relay.py).
"""

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

log = logging.getLogger("rekorder.doorbird")

TIMEOUT = 10.0
MAX_BYTES = 64 * 1024


class DeviceInfoError(Exception):
    def __init__(self, message, status=502):
        Exception.__init__(self, message)
        self.message = message
        self.status = status


def info_url(camera_url, base=None):
    """http://<host of the camera URL>/bha-api/info.cgi (``base`` replaces scheme+host for tests)."""
    if base:
        return base.rstrip("/") + "/bha-api/info.cgi"
    host = urllib.parse.urlsplit(camera_url).hostname
    if not host:
        raise DeviceInfoError("In der Adresse der Kamera fehlt die IP-Adresse.", 400)
    return "http://%s/bha-api/info.cgi" % ("[%s]" % host if ":" in host else host)


def parse_info(raw):
    """info.cgi JSON -> {'device_type', 'firmware', 'build'} (missing values are None)."""
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
        version = data["BHA"]["VERSION"][0]
        if not isinstance(version, dict):
            raise TypeError
    except (ValueError, KeyError, IndexError, TypeError):
        raise DeviceInfoError("Die Station hat keine verständliche Geräteauskunft geliefert.")

    def text(key):
        value = version.get(key)
        return str(value)[:100] if value not in (None, "") else None

    return {"device_type": text("DEVICE-TYPE"), "firmware": text("FIRMWARE"), "build": text("BUILD_NUMBER")}


def fetch_info(camera_url, username, password, timeout=TIMEOUT, base=None):
    url = info_url(camera_url, base)
    mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    mgr.add_password(None, url, username or "", password or "")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                         urllib.request.HTTPDigestAuthHandler(mgr),
                                         urllib.request.HTTPBasicAuthHandler(mgr))
    try:
        with opener.open(url, timeout=timeout) as resp:
            status = resp.status
            body = resp.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if code in (401, 403):
            raise DeviceInfoError("Die Station hat die Anmeldung abgelehnt (Benutzername oder Passwort).")
        if code == 423:
            raise DeviceInfoError("Die Station sperrt nach einer falschen Anmeldung für eine Minute. "
                                  "Bitte kurz warten und erneut versuchen.")
        raise DeviceInfoError("Die Station antwortet mit Fehler %d." % code)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        log.info("Geräteauskunft von %s fehlgeschlagen: %s", urllib.parse.urlsplit(url).hostname, reason)
        raise DeviceInfoError("Die Station ist nicht erreichbar.")
    if status == 204:
        raise DeviceInfoError("Dieser Benutzer darf die Geräteauskunft nicht abrufen.")
    if len(body) > MAX_BYTES:
        raise DeviceInfoError("Die Antwort der Station ist zu groß.")
    return parse_info(body)
