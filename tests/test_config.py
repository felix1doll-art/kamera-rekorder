"""Config defaults, loading, validation."""

import json
import os
import unittest

import _util  # noqa: F401
from rekorder import config as c
from rekorder.config import ValidationError


class EnvMixin:
    def set_env(self, key, value):
        old = os.environ.get(key)
        self.addCleanup(lambda: os.environ.__setitem__(key, old) if old is not None else os.environ.pop(key, None))
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


class ConfigFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _util.make_tempdir("config-")

    def tearDown(self):
        _util.remove_tempdir(self.tmp)

    def test_missing_file_created_with_defaults(self):
        store = c.ConfigStore(self.tmp)
        self.assertTrue(store.created)
        with open(os.path.join(self.tmp, "config.json")) as fh:
            data = json.load(fh)
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["web"], {"host": "127.0.0.1", "port": 8642})
        self.assertEqual(data["storage"]["path"], os.path.join(self.tmp, "Aufnahmen"))
        self.assertEqual(data["retention"], {"max_age_enabled": True, "max_age_days": 7, "min_free_gb": 10,
                                             "max_total_enabled": True, "max_total_gb": 50})
        self.assertEqual(data["segment_seconds"], 600)
        self.assertEqual(data["cameras"], [])

    def test_atomic_update_and_reload(self):
        store = c.ConfigStore(self.tmp)

        def fn(cfg):
            cfg["segment_seconds"] = 30
        store.update(fn)
        self.assertEqual(c.ConfigStore(self.tmp).get()["segment_seconds"], 30)
        self.assertEqual([n for n in os.listdir(self.tmp) if n.startswith(".tmp")], [])

    def test_failed_update_keeps_old_state(self):
        store = c.ConfigStore(self.tmp)

        def fn(cfg):
            cfg["segment_seconds"] = 99
            raise ValidationError("x")
        with self.assertRaises(ValidationError):
            store.update(fn)
        self.assertEqual(store.get()["segment_seconds"], 600)

    def test_broken_file_is_kept_aside(self):
        with open(os.path.join(self.tmp, "config.json"), "w") as fh:
            fh.write("{kaputt")
        store = c.ConfigStore(self.tmp)
        self.assertEqual(store.get()["cameras"], [])
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "config.json.defekt")))

    def test_normalize_drops_invalid_cameras_and_values(self):
        raw = {"segment_seconds": 5, "retention": {"max_age_days": 0, "min_free_gb": 20},
               "cameras": [
                   {"id": "cam-abcdef", "name": "Gut", "folder": "Gut", "url": "rtsp://h/x", "username": "u"},
                   {"id": "cam-abcdef", "name": "Doppelt", "folder": "Anders", "url": "rtsp://h/x"},
                   {"id": "böse", "name": "X", "folder": "X"},
                   {"id": "cam-123456", "name": "Pfad", "folder": "../etc"},
               ]}
        cfg = c.normalize_config(raw, self.tmp)
        self.assertEqual(cfg["segment_seconds"], 600)
        self.assertEqual(cfg["retention"]["max_age_days"], 7)
        self.assertEqual(cfg["retention"]["min_free_gb"], 20)
        self.assertEqual([x["id"] for x in cfg["cameras"]], ["cam-abcdef"])
        self.assertTrue(cfg["cameras"][0]["enabled"])


class ValidationTests(EnvMixin, unittest.TestCase):
    def assertField(self, field, fn, *args):
        with self.assertRaises(ValidationError) as cm:
            fn(*args)
        self.assertEqual(cm.exception.field, field)
        return cm.exception

    def test_retention_bounds(self):
        base = c.default_config("/")["retention"]
        self.assertEqual(c.validate_retention({"max_age_days": 1}, base)["max_age_days"], 1)
        self.assertEqual(c.validate_retention({"max_age_days": 3650}, base)["max_age_days"], 3650)
        self.assertEqual(c.validate_retention({"max_age_days": 5.0}, base)["max_age_days"], 5)
        for bad in (0, 3651, 2.5, "7", True, None):
            self.assertField("max_age_days", c.validate_retention, {"max_age_days": bad}, base)
        for bad in (0, 0.5, 10001, "10", False):
            self.assertField("min_free_gb", c.validate_retention, {"min_free_gb": bad}, base)
        self.assertEqual(c.validate_retention({"min_free_gb": 2.5}, base)["min_free_gb"], 2.5)
        for bad in (0, 100001, None):
            self.assertField("max_total_gb", c.validate_retention, {"max_total_gb": bad}, base)
        self.assertEqual(c.validate_retention({"max_total_gb": 100000}, base)["max_total_gb"], 100000)
        for bad in (1, "true", None):
            self.assertField("max_age_enabled", c.validate_retention, {"max_age_enabled": bad}, base)
        self.assertField("foo", c.validate_retention, {"foo": 1}, base)

    def test_retention_messages_are_german(self):
        e = self.assertField("max_age_days", c.validate_retention, {"max_age_days": 0}, None)
        self.assertIn("1 bis 3650", e.message)

    def test_segment_seconds(self):
        self.assertEqual(c.validate_segment_seconds(10), 10)
        self.assertEqual(c.validate_segment_seconds(3600), 3600)
        for bad in (9, 3601, "600"):
            self.assertField("segment_seconds", c.validate_segment_seconds, bad)

    def test_name(self):
        self.assertEqual(c.validate_name("  DoorBird .31 "), "DoorBird .31")
        self.assertEqual(c.validate_name("x" * 60), "x" * 60)
        for bad in ("", "   ", "x" * 61, None, 5, "a\nb"):
            self.assertField("name", c.validate_name, bad)

    def test_url_rejects_credentials(self):
        self.set_env("KR_ALLOW_TEST_URLS", None)
        for bad in ("rtsp://user:pass@192.168.1.31/x", "rtsp://user@192.168.1.31/x",
                    "rtsp://:pw@host/x"):
            e = self.assertField("url", c.validate_url, bad)
            self.assertIn("eigenen Felder", e.message)
            self.assertNotIn("pass", e.message)

    def test_url_schemes(self):
        self.set_env("KR_ALLOW_TEST_URLS", None)
        self.assertEqual(c.validate_url(" rtsp://192.168.1.31:554/mpeg/media.amp "),
                         "rtsp://192.168.1.31:554/mpeg/media.amp")
        c.validate_url("rtsps://kamera.local/x")
        for bad in ("http://h/x", "tcp://127.0.0.1:1", "file:///tmp/x", "ftp://h", "192.168.1.31",
                    "rtsp://", "rtsp://h:99999/x", "rtsp://h/a b", "", None):
            self.assertField("url", c.validate_url, bad)
        self.set_env("KR_ALLOW_TEST_URLS", "1")
        for ok in ("tcp://127.0.0.1:1234", "udp://127.0.0.1:1234", "http://127.0.0.1/x", "file:///tmp/x.ts"):
            c.validate_url(ok)
        self.assertField("url", c.validate_url, "ftp://h/x")

    def test_username_password(self):
        self.assertEqual(c.validate_username(None), "")
        self.assertEqual(c.validate_username(" abc "), "abc")
        self.assertField("username", c.validate_username, "a\tb")
        self.assertEqual(c.validate_password(" p w "), " p w ")  # passwords are not trimmed
        self.assertField("password", c.validate_password, "a\nb")
        self.assertField("password", c.validate_password, 5)

    def test_derive_folder(self):
        self.assertEqual(c.derive_folder("DoorBird .31", []), "DoorBird-31")
        self.assertEqual(c.derive_folder("Haustür Süd", []), "Haustuer-Sued")
        self.assertEqual(c.derive_folder("../../etc", []), "etc")
        self.assertEqual(c.derive_folder("///", []), "Kamera")
        self.assertEqual(c.derive_folder("DoorBird .31", ["DoorBird-31"]), "DoorBird-31-2")
        self.assertEqual(c.derive_folder("DoorBird .31", ["doorbird-31", "DoorBird-31-2"]), "DoorBird-31-3")
        self.assertRegex(c.derive_folder("Ärger & Ölß 😀", []), r"^[A-Za-z0-9_-]+$")

    def test_new_camera_id(self):
        cid = c.new_camera_id(set())
        self.assertRegex(cid, c.ID_RE.pattern)


if __name__ == "__main__":
    unittest.main()
