"""HTTP server: static files from app/web and the JSON API (spec 6)."""

import json
import logging
import os
import posixpath
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .config import ValidationError

log = logging.getLogger("rekorder.http")

MAX_BODY = 64 * 1024
WEB_ROOT = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web"))

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".txt": "text/plain; charset=utf-8",
    ".woff2": "font/woff2",
}

PLACEHOLDER = """<!doctype html>
<html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Kamera-Rekorder</title>
<style>body{font-family:-apple-system,system-ui,sans-serif;margin:2rem;line-height:1.5;color:#222;background:#fff}
@media (prefers-color-scheme: dark){body{color:#eee;background:#1c1c1e}}</style></head>
<body><h1>Kamera-Rekorder</h1>
<p>Der Aufnahmedienst läuft. Die Bedienoberfläche ist noch nicht installiert.</p>
<p>Der aktuelle Zustand steht technisch unter <a href="/api/status">/api/status</a>.</p>
</body></html>
"""

_CAMERA_RE = re.compile(r"^/api/cameras/(cam-[0-9a-f]{6,32})$")
_RESTART_RE = re.compile(r"^/api/cameras/(cam-[0-9a-f]{6,32})/restart$")
_INFO_RE = re.compile(r"^/api/cameras/(cam-[0-9a-f]{6,32})/info$")


class ApiError(Exception):
    def __init__(self, status, message, field=None):
        Exception.__init__(self, message)
        self.status = status
        self.message = message
        self.field = field


class Handler(BaseHTTPRequestHandler):
    server_version = "KameraRekorder"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # quiet access log (goes to the technical log at debug level)
    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    @property
    def service(self):
        return self.server.service

    # ------------------------------------------------------------ responses
    def _send(self, status, body, content_type="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if content_type.startswith("text/html"):
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
                             "frame-ancestors 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, obj):
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _error(self, status, message, field=None):
        body = {"error": message}
        if field:
            body["field"] = field
        self._json(status, body)

    # ------------------------------------------------------------ guards
    def _port(self):
        return self.server.server_address[1]

    def _check_host_origin(self):
        port = self._port()
        allowed = {"localhost:%d" % port, "127.0.0.1:%d" % port, "[::1]:%d" % port}
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in allowed:
            raise ApiError(403, "Zugriff nur über http://localhost:{} erlaubt.".format(port))
        origin = self.headers.get("Origin")
        if origin is not None and origin.strip().lower() != "http://" + host:
            raise ApiError(403, "Anfrage von einer fremden Seite abgelehnt.")

    def _check_write_headers(self):
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise ApiError(415, "Anfrage abgelehnt: Inhalt muss JSON sein.")
        if (self.headers.get("X-Kamera-Rekorder") or "").strip() != "1":
            raise ApiError(403, "Anfrage abgelehnt: Kennung der Bedienoberfläche fehlt.")

    def _read_body(self):
        if self.headers.get("Transfer-Encoding"):
            raise ApiError(411, "Anfrage abgelehnt: Länge des Inhalts fehlt.")
        raw_len = self.headers.get("Content-Length")
        if raw_len is None or raw_len.strip() == "":
            return {}
        try:
            length = int(raw_len)
        except ValueError:
            raise ApiError(400, "Ungültige Anfrage.")
        if length < 0:
            raise ApiError(400, "Ungültige Anfrage.")
        if length > MAX_BODY:
            self.close_connection = True
            raise ApiError(413, "Die Anfrage ist zu groß (höchstens 64 kB).")
        data = self.rfile.read(length) if length else b""
        if not data.strip():
            return {}
        try:
            obj = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ApiError(400, "Ungültige Anfrage: kein gültiges JSON.")
        if not isinstance(obj, dict):
            raise ApiError(400, "Ungültige Anfrage: JSON-Objekt erwartet.")
        return obj

    # ------------------------------------------------------------ dispatch
    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")

    def do_PATCH(self):
        self._handle("PATCH")

    def _handle(self, method):
        try:
            self._check_host_origin()
            parsed = urllib.parse.urlsplit(self.path)
            path = parsed.path
            if not path.startswith("/api/"):
                if method != "GET":
                    raise ApiError(405, "Diese Aktion ist hier nicht möglich.")
                return self._static(path)
            body = {}
            if method != "GET":
                self._check_write_headers()
                body = self._read_body()
            self._api(method, path, urllib.parse.parse_qs(parsed.query), body)
        except ApiError as exc:
            if method != "GET":
                self.close_connection = True  # body may be unread
            self._error(exc.status, exc.message, exc.field)
        except ValidationError as exc:
            self._error(exc.status, exc.message, exc.field)
        except Exception:
            log.exception("Fehler bei %s %s", method, self.path.split("?")[0])
            self._error(500, "Interner Fehler im Aufnahmedienst. Details stehen im technischen Protokoll.")

    def _api(self, method, path, query, body):
        svc = self.service
        if path == "/api/status" and method == "GET":
            return self._json(200, svc.status())
        if path == "/api/events" and method == "GET":
            try:
                limit = int((query.get("limit") or ["100"])[0])
            except ValueError:
                raise ApiError(400, "Ungültiger Wert für limit.", "limit")
            limit = max(1, min(limit, 500))
            return self._json(200, {"events": svc.events.latest(limit)})
        if path == "/api/volumes" and method == "GET":
            return self._json(200, svc.volumes())
        if path == "/api/retention" and method == "PUT":
            svc.set_retention(body)
            return self._json(200, svc.status())
        if path == "/api/storage" and method == "PUT":
            svc.set_storage(body)
            return self._json(200, svc.status())
        if path == "/api/cameras" and method == "POST":
            svc.add_camera(body)
            return self._json(200, svc.status())
        m = _CAMERA_RE.match(path)
        if m and method == "PUT":
            svc.update_camera(m.group(1), body)
            return self._json(200, svc.status())
        if m and method == "DELETE":
            svc.delete_camera(m.group(1))
            return self._json(200, svc.status())
        m = _RESTART_RE.match(path)
        if m and method == "POST":
            svc.restart_camera(m.group(1))
            return self._json(200, svc.status())
        m = _INFO_RE.match(path)
        if m and method == "GET":
            return self._json(200, {"camera": m.group(1), "info": svc.camera_info(m.group(1))})
        if path == "/api/cleanup" and method == "POST":
            svc.request_cleanup()
            return self._json(200, svc.status())
        if path == "/api/open-folder" and method == "POST":
            svc.open_folder(body)
            return self._json(200, svc.status())
        known = {"/api/status", "/api/events", "/api/volumes", "/api/retention", "/api/storage",
                 "/api/cameras", "/api/cleanup", "/api/open-folder"}
        if path in known or _CAMERA_RE.match(path) or _RESTART_RE.match(path) or _INFO_RE.match(path):
            raise ApiError(405, "Diese Aktion ist hier nicht möglich.")
        raise ApiError(404, "Unbekannte Adresse.")

    # ------------------------------------------------------------ static files
    def _static(self, url_path):
        root = self.server.web_root
        rel = urllib.parse.unquote(url_path)
        if "\x00" in rel or "\\" in rel:
            raise ApiError(404, "Nicht gefunden.")
        parts = [p for p in rel.split("/") if p]
        if any(p in ("..", ".") or p.startswith(".") for p in parts):
            raise ApiError(404, "Nicht gefunden.")
        rel = posixpath.join(*parts) if parts else "index.html"
        full = os.path.realpath(os.path.join(root, rel))
        if os.path.isdir(full):
            full = os.path.join(full, "index.html")
        if full != root and not full.startswith(root + os.sep):
            raise ApiError(404, "Nicht gefunden.")
        if not os.path.isfile(full):
            if rel == "index.html":
                return self._send(200, PLACEHOLDER.encode("utf-8"), CONTENT_TYPES[".html"])
            raise ApiError(404, "Nicht gefunden.")
        ext = os.path.splitext(full)[1].lower()
        with open(full, "rb") as fh:
            data = fh.read()
        self._send(200, data, CONTENT_TYPES.get(ext, "application/octet-stream"))


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, service, web_root=WEB_ROOT):
        self.service = service
        self.web_root = os.path.realpath(web_root)
        ThreadingHTTPServer.__init__(self, address, Handler)


def make_server(service, host=None, port=None, web_root=WEB_ROOT):
    cfg = service.config.get()
    host = host or cfg["web"]["host"]
    port = cfg["web"]["port"] if port is None else port
    return Server((host, port), service, web_root)
