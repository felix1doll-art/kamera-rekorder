"""HTTP API: request guards (Host/Origin/headers/Content-Type/body size) and endpoints.

Runs the real Service + Server in-process on an ephemeral port with a temp home and
the file password backend. Cameras used here never start ffmpeg (disabled or
missing password).
"""

import http.client
import json
import os
import threading
import time
import unittest

import _util
from rekorder import storage as storage_mod
from rekorder.redact import Redactor
from rekorder.secrets import FileBackend, SecretStore
from rekorder.server import Server
from rekorder.service import Service

SECRET = 'Sehr geheim: "p@ss/wört#%$\'\\'


class ApiTestBase(unittest.TestCase):
    def setUp(self):
        self.old_env = os.environ.get("KR_ALLOW_TEST_URLS")
        os.environ["KR_ALLOW_TEST_URLS"] = "1"
        self.all_text = []
        self.tmp = _util.make_tempdir("api-")
        self.home = os.path.join(self.tmp, "home")
        self.opened = []
        self.web = os.path.join(self.tmp, "web")
        os.makedirs(self.web)
        with open(os.path.join(self.web, "index.html"), "w") as fh:
            fh.write("<!doctype html><title>Test-UI</title>")
        with open(os.path.join(self.web, "app.js"), "w") as fh:
            fh.write("console.log(1)")
        with open(os.path.join(self.tmp, "geheim.txt"), "w") as fh:
            fh.write("NICHT AUSLIEFERN")
        os.makedirs(self.home)
        store = SecretStore(FileBackend(os.path.join(self.home, "secrets.json")), None)
        self.svc = Service(self.home, secret_store=store, opener=self.opened.append)
        store.redactor = self.svc.redactor
        self.svc.start()
        self.httpd = Server(("127.0.0.1", 0), self.svc, web_root=self.web)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.host = "localhost:%d" % self.port

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.svc.stop()
        _util.remove_tempdir(self.tmp)
        if self.old_env is None:
            os.environ.pop("KR_ALLOW_TEST_URLS", None)
        else:
            os.environ["KR_ALLOW_TEST_URLS"] = self.old_env

    def raw(self, method, path, body=None, headers=None, host="default", length=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        if host == "default":
            host = self.host
        if host is not None:
            conn.putheader("Host", host)
        for k, v in (headers or {}).items():
            conn.putheader(k, v)
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        if length is not None:
            conn.putheader("Content-Length", str(length))
        elif data is not None:
            conn.putheader("Content-Length", str(len(data)))
        conn.endheaders()
        if data is not None and length is None:
            conn.send(data)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8")
        conn.close()
        self.all_text.append(text)
        return resp.status, dict(resp.getheaders()), text

    def call(self, method, path, body=None, extra=None):
        headers = {"Content-Type": "application/json", "X-Kamera-Rekorder": "1"} if method != "GET" else {}
        headers.update(extra or {})
        status, hdrs, text = self.raw(method, path, body if method != "GET" else None, headers)
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        return status, data, hdrs


class GuardTests(ApiTestBase):
    def test_status_ok_and_headers(self):
        status, data, hdrs = self.call("GET", "/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs["Cache-Control"], "no-store")
        self.assertEqual(hdrs["Content-Type"], "application/json; charset=utf-8")
        for key in ("version", "now", "uptime_seconds", "overall", "storage", "retention", "retention_text",
                    "last_cleanup", "cameras"):
            self.assertIn(key, data)
        self.assertRegex(data["now"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$")
        self.assertTrue(data["storage"]["available"])
        self.assertEqual(data["overall"], {"level": "warn", "text": "Noch keine Kamera eingerichtet – es wird nichts aufgenommen"})

    def test_host_header(self):
        for host in ("127.0.0.1:%d" % self.port, "[::1]:%d" % self.port, "LOCALHOST:%d" % self.port):
            self.assertEqual(self.raw("GET", "/api/status", host=host)[0], 200, host)
        for host in (None, "", "evil.example:%d" % self.port, "localhost", "localhost:1",
                     "192.168.1.20:%d" % self.port, "localhost:%d.evil.example" % self.port):
            status, _, text = self.raw("GET", "/api/status", host=host)
            self.assertEqual(status, 403, host)
            self.assertIn("error", json.loads(text))
        self.assertEqual(self.raw("GET", "/", host="evil.example")[0], 403)

    def test_origin(self):
        ok = {"Origin": "http://" + self.host}
        self.assertEqual(self.call("GET", "/api/status", extra=ok)[0], 200)
        for origin in ("http://evil.example", "null", "https://" + self.host, "http://127.0.0.1:%d" % self.port):
            self.assertEqual(self.call("GET", "/api/status", extra={"Origin": origin})[0], 403, origin)
            self.assertEqual(self.call("POST", "/api/cleanup", {}, extra={"Origin": origin})[0], 403, origin)

    def test_write_needs_json_and_custom_header(self):
        status, _, text = self.raw("POST", "/api/cleanup", {}, {"X-Kamera-Rekorder": "1"})
        self.assertEqual(status, 415)
        status, _, _ = self.raw("POST", "/api/cleanup", {}, {"Content-Type": "text/plain", "X-Kamera-Rekorder": "1"})
        self.assertEqual(status, 415)
        status, _, _ = self.raw("POST", "/api/cleanup", {}, {"Content-Type": "application/x-www-form-urlencoded",
                                                             "X-Kamera-Rekorder": "1"})
        self.assertEqual(status, 415)
        status, _, _ = self.raw("POST", "/api/cleanup", {}, {"Content-Type": "application/json"})
        self.assertEqual(status, 403)
        status, _, _ = self.raw("POST", "/api/cleanup", {}, {"Content-Type": "application/json",
                                                             "X-Kamera-Rekorder": "0"})
        self.assertEqual(status, 403)
        status, _, _ = self.raw("DELETE", "/api/cameras/cam-abcdef", None, {})
        self.assertEqual(status, 415)
        status, _, _ = self.raw("POST", "/api/cleanup", {}, {"Content-Type": "application/json; charset=utf-8",
                                                             "X-Kamera-Rekorder": "1"})
        self.assertEqual(status, 200)

    def test_body_limit(self):
        hdr = {"Content-Type": "application/json", "X-Kamera-Rekorder": "1"}
        status, _, text = self.raw("PUT", "/api/retention", None, hdr, length=64 * 1024 + 1)
        self.assertEqual(status, 413)
        self.assertIn("64 kB", json.loads(text)["error"])
        body = json.dumps({"max_age_days": 7, "x": " " * (64 * 1024 - 40)}).encode()
        self.assertLessEqual(len(body), 64 * 1024)
        status, data, _ = self.call("PUT", "/api/retention", body)
        self.assertEqual(status, 400)  # accepted size, rejected unknown field
        self.assertEqual(data["field"], "x")
        status, _, _ = self.raw("PUT", "/api/retention", None, dict(hdr, **{"Transfer-Encoding": "chunked"}))
        self.assertEqual(status, 411)

    def test_bad_json(self):
        self.assertEqual(self.call("PUT", "/api/retention", b"{kaputt")[0], 400)
        self.assertEqual(self.call("PUT", "/api/retention", b"[1,2]")[0], 400)
        self.assertEqual(self.call("PUT", "/api/retention", b"\xff\xfe")[0], 400)

    def test_unknown_and_wrong_method(self):
        status, data, _ = self.call("GET", "/api/gibtsnicht")
        self.assertEqual(status, 404)
        self.assertIn("error", data)
        self.assertEqual(self.call("POST", "/api/status", {})[0], 405)
        self.assertEqual(self.call("GET", "/api/cleanup")[0], 405)
        self.assertEqual(self.call("POST", "/index.html", {})[0], 405)

    def test_static_files_and_traversal(self):
        status, hdrs, text = self.raw("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Test-UI", text)
        self.assertEqual(hdrs["Cache-Control"], "no-store")
        status, hdrs, _ = self.raw("GET", "/app.js?v=1")
        self.assertEqual(status, 200)
        self.assertIn("javascript", hdrs["Content-Type"])
        for p in ("/../geheim.txt", "/%2e%2e/geheim.txt", "/..%2fgeheim.txt", "/%2e%2e%2fgeheim.txt",
                  "//../geheim.txt", "/app.js/../../geheim.txt", "/.%2e/geheim.txt", "/..\\geheim.txt",
                  "/%00", "/.hidden"):
            status, _, text = self.raw("GET", p)
            self.assertEqual(status, 404, p)
            self.assertNotIn("NICHT AUSLIEFERN", text)

    def test_symlink_out_of_web_root_blocked(self):
        os.symlink(os.path.join(self.tmp, "geheim.txt"), os.path.join(self.web, "link.txt"))
        status, _, text = self.raw("GET", "/link.txt")
        self.assertEqual(status, 404)
        self.assertNotIn("NICHT AUSLIEFERN", text)

    def test_placeholder_when_no_index(self):
        os.unlink(os.path.join(self.web, "index.html"))
        status, hdrs, text = self.raw("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("Kamera-Rekorder", text)
        self.assertIn("text/html", hdrs["Content-Type"])


class EndpointTests(ApiTestBase):
    def add(self, **kw):
        body = {"name": "DoorBird .31", "url": "rtsp://192.168.1.31:554/mpeg/media.amp", "username": "abcdef0001",
                "password": "", "enabled": False}
        body.update(kw)
        return self.call("POST", "/api/cameras", body)

    def test_camera_lifecycle_and_no_password_leak(self):
        status, data, _ = self.add(password=SECRET)
        self.assertEqual(status, 200)
        cam = data["cameras"][0]
        cid = cam["id"]
        self.assertRegex(cid, r"^cam-[0-9a-f]{6}$")
        self.assertEqual(cam["folder"], "DoorBird-31")
        self.assertTrue(cam["has_password"])
        self.assertNotIn("password", cam)
        with open(os.path.join(self.home, "config.json")) as fh:
            cfg_text = fh.read()
        self.assertNotIn("geheim", cfg_text)
        self.assertEqual(os.stat(os.path.join(self.home, "secrets.json")).st_mode & 0o777, 0o600)

        # rename keeps folder; partial update
        status, data, _ = self.call("PUT", "/api/cameras/" + cid, {"name": "Haustür"})
        self.assertEqual(status, 200)
        cam = data["cameras"][0]
        self.assertEqual((cam["name"], cam["folder"]), ("Haustür", "DoorBird-31"))
        self.assertTrue(cam["has_password"])
        # empty password = unchanged
        self.call("PUT", "/api/cameras/" + cid, {"password": ""})
        self.assertTrue(self.call("GET", "/api/status")[1]["cameras"][0]["has_password"])
        # clear password + enable -> no_password, no connection attempt
        status, data, _ = self.call("PUT", "/api/cameras/" + cid, {"clear_password": True, "enabled": True})
        self.assertEqual(status, 200)
        self.assertFalse(data["cameras"][0]["has_password"])
        state = self.wait_state(cid, "no_password")
        self.assertEqual(state["level"], "warn")
        self.assertEqual(state["state_text"], "Passwort fehlt")
        self.assertEqual(self.svc.pids._entries, {})
        # restart endpoint
        self.assertEqual(self.call("POST", "/api/cameras/%s/restart" % cid, {})[0], 200)
        # delete
        status, data, _ = self.call("DELETE", "/api/cameras/" + cid)
        self.assertEqual(status, 200)
        self.assertEqual(data["cameras"], [])
        self.assertEqual(self.call("DELETE", "/api/cameras/" + cid)[0], 404)
        self.assertEqual(self.call("PUT", "/api/cameras/cam-ffffff", {"name": "x"})[0], 404)
        self.assertEqual(self.call("POST", "/api/cameras/cam-ffffff/restart", {})[0], 404)

        # no password anywhere
        status, events, _ = self.call("GET", "/api/events?limit=500")
        blob = "\n".join(self.all_text)
        with open(os.path.join(self.home, "logs", "ereignisse.jsonl"), encoding="utf-8") as fh:
            blob += fh.read()
        for needle in (SECRET, "geheim", "p%40ss"):
            self.assertNotIn(needle, blob)
        self.assertTrue(any("hinzugefügt" in e["text"] for e in events["events"]))
        self.assertTrue(any("entfernt" in e["text"] for e in events["events"]))

    def wait_state(self, cid, state, timeout=10):
        deadline = time.time() + timeout
        cam = None
        while time.time() < deadline:
            cams = [c for c in self.call("GET", "/api/status")[1]["cameras"] if c["id"] == cid]
            cam = cams[0] if cams else None
            if cam and cam["state"] == state:
                return cam
            time.sleep(0.2)
        self.fail("state %s not reached: %r" % (state, cam))

    def test_disabled_state(self):
        status, data, _ = self.add()
        cid = data["cameras"][0]["id"]
        cam = self.wait_state(cid, "disabled")
        self.assertEqual(cam["level"], "off")
        self.assertEqual(self.call("GET", "/api/status")[1]["overall"]["text"], "Keine Kamera eingeschaltet – es wird nichts aufgenommen")

    def test_camera_validation(self):
        status, data, _ = self.add(url="rtsp://admin:pw@192.168.1.31/x")
        self.assertEqual(status, 400)
        self.assertEqual(data["field"], "url")
        self.assertIn("eigenen Felder", data["error"])
        self.assertEqual(self.add(name="")[1]["field"], "name")
        self.assertEqual(self.add(name="x" * 61)[1]["field"], "name")
        self.assertEqual(self.add(enabled="ja")[1]["field"], "enabled")
        self.assertEqual(self.add(password="a\nb")[1]["field"], "password")
        self.assertEqual(self.add(bogus=1)[0], 400)
        self.assertEqual(self.call("GET", "/api/status")[1]["cameras"], [])

    def test_folder_unique(self):
        self.add()
        status, data, _ = self.add()
        self.assertEqual([c["folder"] for c in data["cameras"]], ["DoorBird-31", "DoorBird-31-2"])

    def test_retention(self):
        status, data, _ = self.call("PUT", "/api/retention", {"max_age_days": 0})
        self.assertEqual(status, 400)
        self.assertEqual(data["field"], "max_age_days")
        status, data, _ = self.call("PUT", "/api/retention", {
            "max_age_enabled": False, "max_age_days": 30, "min_free_gb": 20,
            "max_total_enabled": True, "max_total_gb": 100})
        self.assertEqual(status, 200)
        self.assertEqual(data["retention"]["max_age_days"], 30)
        self.assertIn("100 GB", data["retention_text"])
        self.assertIsNotNone(data["last_cleanup"])
        with open(os.path.join(self.home, "config.json")) as fh:
            self.assertEqual(json.load(fh)["retention"]["min_free_gb"], 20)

    def test_storage_change(self):
        new = os.path.join(self.tmp, "Neuer Ort", "Aufnahmen")
        status, data, _ = self.call("PUT", "/api/storage", {"path": new})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["storage"]["path"], new)
        self.assertTrue(data["storage"]["available"])
        self.assertTrue(storage_mod.has_marker(new))
        for bad in ("/", "relativ", "/System/x", os.path.expanduser("~"), "/Volumes/GibtEsNicht123/KR"):
            status, data, _ = self.call("PUT", "/api/storage", {"path": bad})
            self.assertEqual(status, 400, bad)
            self.assertEqual(data["field"], "path")
        self.assertEqual(self.call("PUT", "/api/storage", {"path": new, "x": 1})[0], 400)

    def test_marker_removed_makes_storage_unavailable(self):
        os.unlink(os.path.join(self.home, "Aufnahmen", storage_mod.MARKER))
        self.svc.check_storage_now()
        data = self.call("GET", "/api/status")[1]
        self.assertFalse(data["storage"]["available"])
        self.assertIn("Markierungsdatei", data["storage"]["problem"])
        self.assertEqual(data["overall"]["level"], "error")
        # choosing the same folder again re-creates the marker
        self.assertEqual(self.call("PUT", "/api/storage", {"path": os.path.join(self.home, "Aufnahmen")})[0], 200)
        self.assertTrue(self.call("GET", "/api/status")[1]["storage"]["available"])

    def test_open_folder(self):
        status, data, _ = self.add()
        cid = data["cameras"][0]["id"]
        root = os.path.join(self.home, "Aufnahmen")
        self.assertEqual(self.call("POST", "/api/open-folder", {})[0], 200)
        self.assertEqual(self.opened[-1], ["/usr/bin/open", root])
        os.makedirs(os.path.join(root, "DoorBird-31"), exist_ok=True)
        self.assertEqual(self.call("POST", "/api/open-folder", {"camera_id": cid})[0], 200)
        self.assertEqual(self.opened[-1], ["/usr/bin/open", os.path.join(root, "DoorBird-31")])
        self.assertEqual(self.call("POST", "/api/open-folder", {"camera_id": "cam-000000"})[0], 404)
        self.assertEqual(self.call("POST", "/api/open-folder", {"path": "/etc"})[0], 400)
        self.assertEqual(len(self.opened), 2)

    def test_volumes_and_events(self):
        status, data, _ = self.call("GET", "/api/volumes")
        self.assertEqual(status, 200)
        self.assertEqual(data["locations"][0]["path"], os.path.join(self.home, "Aufnahmen"))
        self.assertTrue(data["locations"][0]["is_current"])
        status, data, _ = self.call("GET", "/api/events?limit=1")
        self.assertEqual(len(data["events"]), 1)
        ev = data["events"][0]
        self.assertEqual(set(ev), {"at", "level", "camera_id", "text"})
        self.assertEqual(self.call("GET", "/api/events?limit=abc")[0], 400)

    def test_cleanup_endpoint(self):
        status, data, _ = self.call("POST", "/api/cleanup", {})
        self.assertEqual(status, 200)
        self.assertEqual(data["last_cleanup"]["text"], "Nichts zu löschen")
        self.assertEqual(data["storage"]["recordings_files"], 0)


if __name__ == "__main__":
    unittest.main()
