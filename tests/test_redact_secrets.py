"""Credential URL building, redaction, password backends (file + Keychain)."""

import logging
import os
import stat
import subprocess
import unittest
import urllib.parse

import _util  # noqa: F401
from rekorder import redact
from rekorder.redact import Redactor, build_credential_url, redact_text
from rekorder.secrets import (FileBackend, KeychainBackend, SecretStore, SecretsError,
                              parse_security_g_output)

HARD_PASSWORDS = [
    "einfach",
    "mit Leerzeichen",
    'an"führung',
    "it's",
    "back\\slash",
    "dollar$HOME",
    "at@sign",
    "colon:pw",
    "slash/pw",
    "hash#pw",
    "percent%41pw",
    "Umlaute äöüÄÖÜß",
    'alles: "\'\\$@:/#% äö',
    "deadbeef",          # looks like hex
    "0x41",
    " führend und folgend ",
]


class CredentialUrlTests(unittest.TestCase):
    def test_roundtrip_special_characters(self):
        for pw in HARD_PASSWORDS:
            for user in ("abcdef0001", "user@home", "ü s:er"):
                url = build_credential_url("rtsp://192.168.1.31:554/mpeg/media.amp", user, pw)
                parts = urllib.parse.urlsplit(url)
                self.assertEqual(urllib.parse.unquote(parts.username), user)
                self.assertEqual(urllib.parse.unquote(parts.password), pw)
                self.assertEqual(parts.hostname, "192.168.1.31")
                self.assertEqual(parts.port, 554)
                self.assertEqual(parts.path, "/mpeg/media.amp")
                self.assertNotIn(" ", url)
                self.assertEqual(url.count("@"), 1)

    def test_no_username_leaves_url(self):
        self.assertEqual(build_credential_url("rtsp://h/x", "", "pw"), "rtsp://h/x")

    def test_username_without_password(self):
        self.assertEqual(build_credential_url("rtsp://h/x", "u", ""), "rtsp://u@h/x")

    def test_exact_encoding(self):
        self.assertEqual(build_credential_url("rtsp://h:554/p?q=1", "a b", "p@:/#%ä"),
                         "rtsp://a%20b:p%40%3A%2F%23%25%C3%A4@h:554/p?q=1")


class RedactTests(unittest.TestCase):
    def test_userinfo_removed_by_regex(self):
        line = "[rtsp @ 0x1] Could not open rtsp://admin:geheim123@192.168.1.31:554/mpeg/media.amp"
        out = redact_text(line)
        self.assertNotIn("geheim123", out)
        self.assertNotIn("admin", out)
        self.assertIn("rtsp://***@192.168.1.31:554", out)

    def test_known_password_raw_and_encoded(self):
        for pw in HARD_PASSWORDS:
            url = build_credential_url("rtsp://h/x", "u", pw)
            for line in ("Fehler: " + pw + " am Ende", "url " + url, "enc " + urllib.parse.quote(pw, safe=""),
                         "plus " + urllib.parse.quote_plus(pw), "Server said: " + url.replace("rtsp://", "")):
                out = redact_text(line, [pw])
                if pw.strip():
                    self.assertNotIn(pw, out, (pw, line))
                    self.assertNotIn(urllib.parse.quote(pw, safe=""), out, (pw, line))

    def test_redactor_keeps_old_passwords_masked(self):
        r = Redactor()
        r.set_secret("cam-1", "altesPasswort")
        r.set_secret("cam-1", "neuesPasswort")
        self.assertEqual(r.clean("x altesPasswort neuesPasswort"), "x *** ***")
        r.forget("cam-1")
        self.assertEqual(r.clean("neuesPasswort"), "***")

    def test_longer_secret_first(self):
        self.assertEqual(redact_text("abcdef", ["abc", "abcdef"]), "***")

    def test_logging_filter_masks_passwords(self):
        from rekorder.__main__ import RedactFilter
        redact.GLOBAL.set_secret("test-log", "Pa55 wört!")
        self.addCleanup(redact.GLOBAL.forget, "test-log")
        rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "Fehler mit %s und %s", ("Pa55 wört!",
                                "rtsp://u:x@h/"), None)
        RedactFilter().filter(rec)
        msg = rec.getMessage()
        self.assertNotIn("Pa55 wört!", msg)
        self.assertNotIn("u:x@", msg)
        try:
            raise ValueError("kaputt: Pa55 wört!")
        except ValueError:
            import sys
            rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "oops", None, sys.exc_info())
        RedactFilter().filter(rec)
        self.assertNotIn("Pa55 wört!", logging.Formatter().format(rec))


class ParseSecurityOutputTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(parse_security_g_output('keychain: "x"\npassword: "a"b c"\n'), 'a"b c')
        self.assertEqual(parse_security_g_output('password: 0x61622022635C24C3A4  "ab "c\\134$\\303\\244"'),
                         'ab "c\\$ä')
        self.assertEqual(parse_security_g_output('password: "deadbeef"'), "deadbeef")
        self.assertEqual(parse_security_g_output("password: "), "")
        with self.assertRaises(SecretsError):
            parse_security_g_output("nichts")


class FileBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _util.make_tempdir("secrets-")

    def tearDown(self):
        _util.remove_tempdir(self.tmp)

    def test_roundtrip_and_mode(self):
        path = os.path.join(self.tmp, "secrets.json")
        store = SecretStore(FileBackend(path), Redactor())
        for i, pw in enumerate(HARD_PASSWORDS):
            store.set("cam-%06d" % i, pw)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        fresh = SecretStore(FileBackend(path))
        for i, pw in enumerate(HARD_PASSWORDS):
            self.assertEqual(fresh.get("cam-%06d" % i), pw)
        fresh.delete("cam-000000")
        self.assertIsNone(SecretStore(FileBackend(path)).get("cam-000000"))
        self.assertFalse(fresh.has("cam-000000"))
        self.assertTrue(fresh.has("cam-000001"))

    def test_store_registers_with_redactor(self):
        r = Redactor()
        store = SecretStore(FileBackend(os.path.join(self.tmp, "s.json")), r)
        store.set("cam-aaaaaa", "Geheim!")
        self.assertEqual(r.clean("x Geheim! y"), "x *** y")


TEST_SERVICE = "KameraRekorderTest"


def keychain_usable():
    try:
        p = subprocess.run(["/usr/bin/security", "find-generic-password", "-a", "probe-does-not-exist",
                            "-s", TEST_SERVICE], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, "security nicht ausführbar: %s" % exc
    if p.returncode not in (0, 44):
        return False, "security liefert Code %d (Schlüsselbund gesperrt oder Sandbox?)" % p.returncode
    return True, ""


_KC_OK, _KC_WHY = keychain_usable()


@unittest.skipUnless(_KC_OK, "Schlüsselbund nicht nutzbar: " + _KC_WHY)
class KeychainTests(unittest.TestCase):
    ACCOUNTS = []

    def setUp(self):
        self.backend = KeychainBackend(service=TEST_SERVICE)

    def tearDown(self):
        for acc in self.ACCOUNTS:
            try:
                self.backend.delete(acc)
            except SecretsError:
                pass

    def test_roundtrip_hard_passwords(self):
        acc = "cam-test01"
        self.ACCOUNTS.append(acc)
        for pw in HARD_PASSWORDS:
            self.backend.set(acc, pw)       # set() itself verifies by reading back
            self.assertEqual(self.backend.get(acc), pw)
        self.backend.delete(acc)
        self.assertIsNone(self.backend.get(acc))
        self.backend.delete(acc)  # deleting a missing entry is fine

    def test_password_not_in_process_arguments(self):
        # The command line of `security -i` carries no password; the command goes via stdin.
        import rekorder.secrets as sec
        seen = []
        real_run = sec.subprocess.run

        def spy(argv, *a, **kw):
            seen.append((list(argv), kw.get("input")))
            return real_run(argv, *a, **kw)
        sec.subprocess.run = spy
        acc = "cam-test02"
        self.ACCOUNTS.append(acc)
        try:
            self.backend.set(acc, "Sichtbar?Nein")
        finally:
            sec.subprocess.run = real_run
        hexpw = "Sichtbar?Nein".encode().hex()
        for argv, stdin in seen:
            self.assertNotIn("Sichtbar?Nein", " ".join(argv))
            self.assertNotIn(hexpw, " ".join(argv))
        self.assertTrue(any(stdin and hexpw.encode() in stdin for _, stdin in seen))

    def test_rejects_unsafe_account(self):
        with self.assertRaises(SecretsError):
            self.backend.set("cam x; rm", "pw")


if __name__ == "__main__":
    unittest.main()
