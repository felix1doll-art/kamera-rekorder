"""Benachrichtigung per Webhook (KR_NOTIFY_URL)."""

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

import _util  # noqa: F401
from rekorder import benachrichtigung


class _Handler(BaseHTTPRequestHandler):
    empfangen = []

    def do_POST(self):  # noqa: N802
        laenge = int(self.headers.get("Content-Length") or 0)
        _Handler.empfangen.append((dict(self.headers), json.loads(self.rfile.read(laenge))))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *a):
        pass


class WebhookTests(unittest.TestCase):
    def setUp(self):
        _Handler.empfangen = []
        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d/hook" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_ohne_url_nichts_senden(self):
        with mock.patch.dict(os.environ, {"KR_NOTIFY_URL": "", "KR_MAIL": ""}):
            self.assertTrue(benachrichtigung.senden("Betreff", ["a"]))
        self.assertEqual(_Handler.empfangen, [])

    def test_senden_mit_token(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as fh:
            fh.write("geheim123\n")
        self.addCleanup(os.unlink, fh.name)
        env = {"KR_NOTIFY_URL": self.url, "KR_NOTIFY_TOKEN_FILE": fh.name, "KR_MAIL": ""}
        with mock.patch.dict(os.environ, env):
            self.assertTrue(benachrichtigung.senden("Betreff", ["Zeile 1", "Zeile 2"]))
        headers, daten = _Handler.empfangen[0]
        self.assertEqual(headers.get("Authorization"), "Bearer geheim123")
        self.assertEqual(daten["subject"], "Betreff")
        self.assertEqual(daten["text"], "Zeile 1\nZeile 2")

    def test_eigener_header(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as fh:
            fh.write("abc")
        self.addCleanup(os.unlink, fh.name)
        env = {"KR_NOTIFY_URL": self.url, "KR_NOTIFY_TOKEN_FILE": fh.name, "KR_NOTIFY_HEADER": "X-Token",
               "KR_MAIL": ""}
        with mock.patch.dict(os.environ, env):
            self.assertTrue(benachrichtigung.senden("B", ["x"]))
        self.assertEqual(_Handler.empfangen[0][0].get("X-Token"), "abc")

    def test_fehlende_token_datei(self):
        env = {"KR_NOTIFY_URL": self.url, "KR_NOTIFY_TOKEN_FILE": "/gibt/es/nicht", "KR_MAIL": ""}
        with mock.patch.dict(os.environ, env):
            self.assertFalse(benachrichtigung.senden("B", ["x"]))


if __name__ == "__main__":
    unittest.main()
