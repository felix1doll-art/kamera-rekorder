"""DoorBird device info (info.cgi): URL, parsing, HTTP status handling, API route."""

import base64
import json
import socket
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import _util  # noqa: F401 - puts app/ on sys.path
from rekorder import doorbird
from test_api import ApiTestBase

USER, PASSWORD = "ghabcd0001", 'gehe:im@#"'
INFO = {"BHA": {"RETURNCODE": "1", "VERSION": [{"FIRMWARE": "000150", "BUILD_NUMBER": "15870439",
                                                  "PRIMARY_MAC_ADDR": "1CCAE3700000", "DEVICE-TYPE": "DoorBird D2101V"}]}}


class FakeStation(BaseHTTPRequestHandler):
    mode = "ok"
    seen_paths = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        FakeStation.seen_paths.append(self.path)
        expected = "Basic " + base64.b64encode(("%s:%s" % (USER, PASSWORD)).encode()).decode()
        if self.mode == "locked":
            return self._send(423, b"")
        if self.headers.get("Authorization") != expected:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="DoorBird"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.mode == "nocontent":
            return self._send(204, b"")
        if self.mode == "garbage":
            return self._send(200, b"<html>nope</html>")
        self._send(200, json.dumps(INFO).encode())

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)


class DoorbirdTests(unittest.TestCase):
    def setUp(self):
        FakeStation.mode = "ok"
        FakeStation.seen_paths = []
        self.httpd = HTTPServer(("127.0.0.1", 0), FakeStation)
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def fetch(self, password=PASSWORD):
        return doorbird.fetch_info("rtsp://192.168.1.96:554/mpeg/media.amp", USER, password, timeout=5,
                                   base=self.base)

    def test_info_url_uses_camera_host_on_port_80(self):
        self.assertEqual(doorbird.info_url("rtsp://192.168.1.96:554/mpeg/media.amp"),
                         "http://192.168.1.96/bha-api/info.cgi")
        self.assertEqual(doorbird.info_url("rtsp://[fe80::1]:554/x"), "http://[fe80::1]/bha-api/info.cgi")

    def test_ok_returns_only_model_firmware_build(self):
        self.assertEqual(self.fetch(), {"device_type": "DoorBird D2101V", "firmware": "000150", "build": "15870439"})
        self.assertEqual(FakeStation.seen_paths[-1], "/bha-api/info.cgi")

    def test_old_firmware_without_device_type(self):
        raw = json.dumps({"BHA": {"VERSION": [{"FIRMWARE": "000096", "BUILD_NUMBER": "41865"}]}}).encode()
        self.assertEqual(doorbird.parse_info(raw), {"device_type": None, "firmware": "000096", "build": "41865"})

    def test_wrong_password(self):
        with self.assertRaises(doorbird.DeviceInfoError) as cm:
            self.fetch(password="falsch")
        self.assertIn("Anmeldung abgelehnt", cm.exception.message)
        self.assertNotIn("falsch", cm.exception.message)

    def test_locked_no_permission_garbage(self):
        for mode, text in (("locked", "eine Minute"), ("nocontent", "nicht abrufen"), ("garbage", "verständliche")):
            FakeStation.mode = mode
            with self.assertRaises(doorbird.DeviceInfoError) as cm:
                self.fetch()
            self.assertIn(text, cm.exception.message, mode)

    def test_unreachable(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        closed_port = s.getsockname()[1]
        s.close()  # nothing listens there now
        with self.assertRaises(doorbird.DeviceInfoError) as cm:
            doorbird.fetch_info("rtsp://x/", USER, PASSWORD, timeout=5, base="http://127.0.0.1:%d" % closed_port)
        self.assertIn("nicht erreichbar", cm.exception.message)


class InfoRouteTests(ApiTestBase):
    def test_unknown_camera_and_missing_password(self):
        status, data, _ = self.call("GET", "/api/cameras/cam-abcdef/info")
        self.assertEqual(status, 404)
        status, data, _ = self.call("POST", "/api/cameras", {
            "name": "DoorBird .96", "url": "rtsp://192.168.1.96:554/mpeg/media.amp", "username": "abcdef0001",
            "password": "", "enabled": False})
        self.assertEqual(status, 200)
        cid = data["cameras"][0]["id"]
        status, data, _ = self.call("GET", "/api/cameras/%s/info" % cid)
        self.assertEqual(status, 409)
        self.assertIn("kein Passwort", data["error"])
        status, _, _ = self.call("POST", "/api/cameras/%s/info" % cid, {})
        self.assertEqual(status, 405)


if __name__ == "__main__":
    unittest.main()
